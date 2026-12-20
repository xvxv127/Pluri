"""CLOSE send, pre-send refusal, recovery and tracking. SIMULATED fakes only."""

from __future__ import annotations

import asyncio
import logging
from decimal import Decimal
from uuid import UUID

import pytest
from pydantic import SecretStr
from tests.engine.executor_support import (
    NOW,
    USER,
    CrashNow,
    FakeClock,
    FakeProvider,
    FakeSleeper,
    FaultRepo,
    fake_instrument,
    make_executor,
    make_order,
    pending_exec_leg,
    plan_intent,
    store_action,
)
from tests.engine.recovery_support import (
    READY,
    LookupOnlyAdapter,
    LookupProvider,
    ScriptedLookup,
    fake_exchange,
    make_job,
    make_lookup_order,
)
from tests.engine.test_executor_crash import _lookup_margin_delays
from tests.engine.test_resend import FakePreflight, ResendAdapter
from tests.engine.tracking_support import make_tracker
from tests.pause_support import AllowAllGate

from pluri_api.domain.enums import (
    ExchangeEnvironment,
    MarginMode,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionSide,
    RequestType,
    TimeInForce,
)
from pluri_api.domain.errors import ExchangeRejected
from pluri_api.domain.ids import derive_client_order_id
from pluri_api.domain.models import OrderIntent, Position
from pluri_api.engine.enums import ActionStatus, LegStatus
from pluri_api.engine.executor import ClosePositionAdapter, PlaceOrderAdapter, ResultCode
from pluri_api.engine.models import AdapterPlaced, AdapterRejected, AdapterUnclear, AttemptStarted
from pluri_api.engine.presend import ClosePreSendChecker
from pluri_api.engine.recovery import RecoveryResult
from pluri_api.engine.resend import ResendCode, ResendConfig, ResendService
from pluri_api.engine.tracking import TrackingResult
from pluri_api.exchanges.fake import FaultKind, FaultPlan
from pluri_api.exchanges.session import AdapterSession

REQUEST = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa8")
LEG = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbb8")
LEG2 = UUID("cccccccc-cccc-cccc-cccc-ccccccccccc8")
LEG3 = UUID("dddddddd-dddd-dddd-dddd-ddddddddddd8")


def _session(account_ref: str = "acct-1") -> AdapterSession:
    return AdapterSession(
        account_ref=account_ref,
        exchange_code="fake",
        environment=ExchangeEnvironment.TESTNET,
        secrets={"api_key": SecretStr("test-only-secret")},
    )


def _position(size: str = "1", side: PositionSide = PositionSide.LONG) -> Position:
    return Position.model_validate(
        {
            "instrument": fake_instrument(),
            "side": side,
            "size": size,
            "entry_price": "100",
            "mark_price": "100",
            "leverage": 5,
            "margin_mode": MarginMode.CROSS,
            "unrealized_pnl": "0",
        }
    )


async def _open_long(adapter, account_ref: str = "acct-1", size: str = "1") -> None:
    adapter.set_price("FAKE-AAA", Decimal("100"), Decimal("0"))
    await adapter.place_order(
        _session(account_ref),
        OrderIntent.model_validate(
            {
                "client_order_id": f"open{account_ref.replace('-', '')}",
                "instrument": fake_instrument(),
                "order_side": OrderSide.BUY,
                "order_type": OrderType.MARKET,
                "quantity": size,
                "limit_price": None,
                "time_in_force": TimeInForce.IOC,
                "reduce_only": False,
            }
        ),
    )


class RecordingClose:
    """TEST ONLY. Records close_position and refuses place_order."""

    def __init__(self, inner) -> None:
        self.inner = inner
        self.close_calls: list[dict[str, object]] = []
        self.place_calls = 0

    async def get_positions(self, session: AdapterSession):
        return await self.inner.get_positions(session)

    async def close_position(
        self,
        session,
        instrument,
        quantity,
        client_order_id,
        position_side=None,
        max_slippage_bps=None,
    ):
        self.close_calls.append(
            {
                "quantity": quantity,
                "client_order_id": client_order_id,
                "position_side": position_side,
                "max_slippage_bps": max_slippage_bps,
                "instrument": instrument.canonical_symbol,
            }
        )
        return await self.inner.close_position(
            session,
            instrument,
            quantity,
            client_order_id,
            position_side=position_side,
            max_slippage_bps=max_slippage_bps,
        )

    async def place_order(self, *args, **kwargs):
        del args, kwargs
        self.place_calls += 1
        raise AssertionError("CLOSE must not call place_order")

    async def get_order_by_client_id(self, session, instrument, client_order_id):
        return await self.inner.get_order_by_client_id(session, instrument, client_order_id)


class ScriptedClose:
    """TEST ONLY. Scripted positions and close_position result."""

    def __init__(
        self,
        positions: list[Position] | None = None,
        *,
        error: BaseException | None = None,
        read_error: BaseException | None = None,
        result=None,
    ) -> None:
        self.positions = positions if positions is not None else [_position()]
        self.error = error
        self.read_error = read_error
        self.result = result
        self.close_calls: list[dict[str, object]] = []

    async def get_positions(self, session: AdapterSession):
        del session
        if self.read_error is not None:
            raise self.read_error
        return list(self.positions)

    async def close_position(
        self,
        session,
        instrument,
        quantity,
        client_order_id,
        position_side=None,
        max_slippage_bps=None,
    ):
        del session
        self.close_calls.append(
            {
                "quantity": quantity,
                "client_order_id": client_order_id,
                "position_side": position_side,
                "max_slippage_bps": max_slippage_bps,
            }
        )
        if self.error is not None:
            raise self.error
        if self.result is not None:
            return self.result
        intent = plan_intent(client_order_id=client_order_id, quantity=quantity)
        return make_order(intent, status=OrderStatus.FILLED, filled=quantity)

    async def place_order(self, *args, **kwargs):
        del args, kwargs
        raise AssertionError("CLOSE must not call place_order")


async def _store_close(repo, request_id=REQUEST, legs=None, quantity=Decimal("1")):
    used = legs or (pending_exec_leg(request_id=request_id, leg_id=LEG, quantity=quantity),)
    await store_action(repo, request_id, used, kind=RequestType.CLOSE)


def _executor(repo, adapter, checker=True):
    return make_executor(
        repo,
        FakeProvider(default=adapter),
        presend_checker=ClosePreSendChecker() if checker else None,
    )


def _started_count(events) -> int:
    return sum(1 for row in events if row.event_type == "AttemptStarted")


def test_place_port_cannot_close_and_close_port_cannot_place() -> None:
    assert "close_position" not in PlaceOrderAdapter.__dict__
    assert "place_order" not in ClosePositionAdapter.__dict__


async def test_happy_close_records_filled_with_exact_args(engine_store) -> None:
    repo = engine_store.repo
    await _store_close(repo)
    exchange = fake_exchange()
    await _open_long(exchange, size="1")
    adapter = RecordingClose(exchange)
    report = await _executor(repo, adapter).execute_stored_action(USER, REQUEST)
    assert report.legs[0].result is ResultCode.SENT_RECORDED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.FILLED
    assert len(adapter.close_calls) == 1
    call = adapter.close_calls[0]
    assert call["quantity"] == Decimal("1")
    assert call["quantity"] is not None
    assert call["max_slippage_bps"] == 50
    assert call["position_side"] is PositionSide.LONG
    assert call["client_order_id"] == derive_client_order_id(REQUEST, LEG, 1)
    assert adapter.place_calls == 0
    spec = await repo.get_order_spec(USER, LEG)
    assert spec.reduce_only is True


async def test_flat_account_at_send_is_presend_refused(engine_store) -> None:
    repo = engine_store.repo
    await _store_close(repo)
    adapter = ScriptedClose(positions=[])
    report = await _executor(repo, adapter).execute_stored_action(USER, REQUEST)
    assert report.legs[0].result is ResultCode.PRESEND_REFUSED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.SKIPPED_INVALID
    assert stored.attempts == ()
    assert adapter.close_calls == []
    assert _started_count(await repo.list_events(USER, LEG)) == 0
    events = await repo.list_events(USER, LEG)
    assert events[0].event_type == "PreflightFailed"


async def test_side_changed_is_presend_refused(engine_store) -> None:
    repo = engine_store.repo
    await _store_close(repo)
    adapter = ScriptedClose(positions=[_position(side=PositionSide.SHORT)])
    report = await _executor(repo, adapter).execute_stored_action(USER, REQUEST)
    assert report.legs[0].result is ResultCode.PRESEND_REFUSED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.SKIPPED_INVALID
    assert adapter.close_calls == []


async def test_smaller_position_is_presend_refused(engine_store) -> None:
    repo = engine_store.repo
    await _store_close(repo, quantity=Decimal("2"))
    adapter = ScriptedClose(positions=[_position(size="1")])
    report = await _executor(repo, adapter).execute_stored_action(USER, REQUEST)
    assert report.legs[0].result is ResultCode.PRESEND_REFUSED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.SKIPPED_INVALID
    assert adapter.close_calls == []


async def test_checker_read_failure_leaves_pending(engine_store) -> None:
    repo = engine_store.repo
    await _store_close(repo)
    adapter = ScriptedClose(read_error=TimeoutError("late"))
    report = await _executor(repo, adapter).execute_stored_action(USER, REQUEST)
    assert report.legs[0].result is ResultCode.CHECK_UNAVAILABLE
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.PENDING
    assert stored.attempts == ()
    assert adapter.close_calls == []
    assert await repo.list_events(USER, LEG) == []


async def test_missing_checker_is_kind_not_supported(engine_store) -> None:
    repo = engine_store.repo
    await _store_close(repo)
    adapter = ScriptedClose()
    report = await make_executor(repo, FakeProvider(default=adapter)).execute_stored_action(
        USER, REQUEST
    )
    assert report.legs[0].result is ResultCode.KIND_NOT_SUPPORTED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.PENDING
    assert adapter.close_calls == []
    assert _started_count(await repo.list_events(USER, LEG)) == 0


async def test_reduce_only_reject_is_shown_and_never_retried(engine_store) -> None:
    repo = engine_store.repo
    await _store_close(repo)
    adapter = ScriptedClose(error=ExchangeRejected("no", "REDUCE", "hidden"))
    executor = _executor(repo, adapter)
    report = await executor.execute_stored_action(USER, REQUEST)
    assert report.legs[0].result is ResultCode.REFUSED_RECORDED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.REJECTED
    assert len(adapter.close_calls) == 1
    again = await executor.execute_stored_action(USER, REQUEST)
    assert again.legs[0].result is ResultCode.SKIPPED_NOT_PENDING
    assert len(adapter.close_calls) == 1


async def test_close_timeout_then_recovery_finds_filled(engine_store) -> None:
    repo = engine_store.repo
    await _store_close(repo)
    plan = FaultPlan()
    plan.arm("close_position", 1, FaultKind.TIMEOUT_AFTER_SEND)
    exchange = fake_exchange()
    exchange._plan = plan
    await _open_long(exchange, size="1")
    adapter = RecordingClose(exchange)
    report = await _executor(repo, adapter).execute_stored_action(USER, REQUEST)
    assert report.legs[0].result is ResultCode.UNCLEAR_RECORDED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.UNCLEAR
    lookup = LookupOnlyAdapter(exchange)
    recovered = await make_job(
        repo, LookupProvider(lookup), clock=FakeClock(READY)
    ).run_once()
    assert recovered.legs[0].result is RecoveryResult.RESOLVED_FOUND
    final = await repo.get_leg(USER, LEG)
    assert final.status is LegStatus.FILLED
    assert lookup.lookups == 1


async def test_close_timeout_not_found_twice_is_not_placed(engine_store) -> None:
    repo = engine_store.repo
    await _store_close(repo)
    await repo.apply_event(
        LEG,
        AttemptStarted(
            sequence=1,
            attempt_no=1,
            not_before_lookup_ms=NOW + 1_000,
            claim_id="claimc",
        ),
        NOW,
    )
    await repo.apply_event(
        LEG,
        AdapterUnclear(sequence=2, attempt_no=1, conclusive_after_ms=NOW + 2_000),
        NOW,
    )
    adapter = ScriptedLookup(result=None)
    report = await make_job(
        repo, LookupProvider(adapter), clock=FakeClock(READY)
    ).run_once()
    assert report.legs[0].result is RecoveryResult.RESOLVED_NOT_PLACED
    assert len(adapter.lookups) == 2
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.NOT_PLACED


async def test_crash_after_claim_never_sends_twice(engine_store) -> None:
    adapter = ScriptedClose()
    wrapped = FaultRepo(engine_store.repo)
    await _store_close(wrapped)
    wrapped.crash_after_started = True
    executor = _executor(wrapped, adapter)
    with pytest.raises(CrashNow):
        await executor.execute_stored_action(USER, REQUEST)
    restarted = engine_store.restart()
    stored = await restarted.get_leg(USER, LEG)
    assert stored.status is LegStatus.SENDING
    assert adapter.close_calls == []
    again = _executor(restarted, adapter)
    report = await again.execute_stored_action(USER, REQUEST)
    assert adapter.close_calls == []
    assert report.legs[0].result is ResultCode.SKIPPED_NOT_PENDING


async def test_close_crash_inside_adapter_keeps_lookup_margin(engine_store) -> None:
    for delay in _lookup_margin_delays(engine_store.name):
        clock = FakeClock(NOW)
        adapter = ScriptedClose(error=CrashNow())
        wrapped = FaultRepo(engine_store.repo)
        wrapped.clock = clock
        wrapped.advance_clock_after_started_ms = delay
        request_id = UUID(int=delay + 100)
        leg_id = UUID(int=delay + 20_000)
        await store_action(
            wrapped,
            request_id,
            (pending_exec_leg(request_id=request_id, leg_id=leg_id),),
            kind=RequestType.CLOSE,
        )
        executor = make_executor(
            wrapped,
            FakeProvider(default=adapter),
            clock=clock,
            presend_checker=ClosePreSendChecker(),
        )
        with pytest.raises(CrashNow):
            await executor.execute_stored_action(USER, request_id)
        stored = await wrapped.get_leg(USER, leg_id)
        assert adapter.close_calls
        assert stored.attempts[-1].not_before_lookup_ms >= NOW + 18_000
        adapter.close_calls.clear()


async def test_two_executes_send_one_close_per_leg(engine_store) -> None:
    repo = engine_store.repo
    await _store_close(repo)
    first = ScriptedClose()
    second = ScriptedClose()
    one = _executor(repo, first)
    two = _executor(repo, second)
    reports = await asyncio.gather(
        one.execute_stored_action(USER, REQUEST),
        two.execute_stored_action(USER, REQUEST),
    )
    assert len(first.close_calls) + len(second.close_calls) == 1
    codes = {reports[0].legs[0].result, reports[1].legs[0].result}
    assert ResultCode.SENT_RECORDED in codes


async def test_partial_ioc_close_keeps_the_fill(engine_store) -> None:
    repo = engine_store.repo
    await _store_close(repo, quantity=Decimal("2"))
    plan = FaultPlan()
    plan.arm("close_position", 1, FaultKind.PARTIAL_FILL, fill_fraction=Decimal("0.5"))
    exchange = fake_exchange()
    exchange._plan = plan
    await _open_long(exchange, size="2")
    adapter = RecordingClose(exchange)
    report = await _executor(repo, adapter).execute_stored_action(USER, REQUEST)
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.CANCELLED
    assert stored.filled_quantity == Decimal("1")
    assert report.action_status is ActionStatus.COMPLETED_WITH_FAILURES
    assert report.legs[0].result is ResultCode.SENT_RECORDED


async def test_one_flat_account_does_not_stop_the_others(engine_store) -> None:
    repo = engine_store.repo
    legs = (
        pending_exec_leg(request_id=REQUEST, leg_id=LEG, account_ref="acct-1"),
        pending_exec_leg(request_id=REQUEST, leg_id=LEG2, account_ref="acct-2"),
        pending_exec_leg(request_id=REQUEST, leg_id=LEG3, account_ref="acct-3"),
    )
    await _store_close(repo, legs=legs)
    exchange = fake_exchange()
    await _open_long(exchange, "acct-1", "1")
    await _open_long(exchange, "acct-2", "1")
    adapter = RecordingClose(exchange)
    report = await _executor(repo, adapter).execute_stored_action(USER, REQUEST)
    by_id = {item.leg.leg_id: item for item in report.legs}
    assert by_id[LEG].leg.status is LegStatus.FILLED
    assert by_id[LEG2].leg.status is LegStatus.FILLED
    assert by_id[LEG3].result is ResultCode.PRESEND_REFUSED
    assert by_id[LEG3].leg.status is LegStatus.SKIPPED_INVALID
    assert len(adapter.close_calls) == 2
    assert report.action_status is ActionStatus.COMPLETED_WITH_FAILURES


async def test_caller_cancel_does_not_lose_the_close_outcome(engine_store) -> None:
    repo = engine_store.repo
    legs = (
        pending_exec_leg(request_id=REQUEST, leg_id=LEG, account_ref="acct-1"),
        pending_exec_leg(request_id=REQUEST, leg_id=LEG2, account_ref="acct-2"),
    )
    await _store_close(repo, legs=legs)
    started = asyncio.Event()
    gate = asyncio.Event()

    class SlowClose(ScriptedClose):
        async def close_position(self, *args, **kwargs):
            started.set()
            await gate.wait()
            return await super().close_position(*args, **kwargs)

    slow = SlowClose()
    fast = ScriptedClose()
    provider = FakeProvider(adapters={"acct-1": slow, "acct-2": fast})
    executor = make_executor(
        repo, provider, presend_checker=ClosePreSendChecker()
    )
    task = asyncio.create_task(executor.execute_stored_action(USER, REQUEST))
    await started.wait()
    for _ in range(50):
        done = await repo.get_leg(USER, LEG2)
        if done.status is not LegStatus.PENDING and done.status is not LegStatus.SENDING:
            break
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    recorded = await repo.get_leg(USER, LEG2)
    assert recorded.status is not LegStatus.PENDING
    slow_leg = await repo.get_leg(USER, LEG)
    assert slow_leg.status in {LegStatus.PENDING, LegStatus.SENDING}
    if slow_leg.attempts:
        assert slow_leg.status is not LegStatus.PENDING
    gate.set()


async def test_fill_tracker_tracks_a_resting_close(engine_store) -> None:
    repo = engine_store.repo
    await _store_close(repo)
    await repo.apply_event(
        LEG,
        AttemptStarted(
            sequence=1,
            attempt_no=1,
            not_before_lookup_ms=NOW + 1_000,
            claim_id="claimt",
        ),
        NOW,
    )
    await repo.apply_event(
        LEG,
        AdapterPlaced(
            sequence=2,
            attempt_no=1,
            order_status=OrderStatus.OPEN,
            filled_quantity=Decimal("0"),
            exchange_order_id="oid-close",
        ),
        NOW,
    )
    stored = await repo.get_leg(USER, LEG)
    adapter = ScriptedLookup(
        result=make_lookup_order(
            client_order_id=stored.attempts[-1].client_order_id,
            status=OrderStatus.FILLED,
            filled=Decimal("1"),
            exchange_order_id="oid-close",
        )
    )
    report = await make_tracker(repo, LookupProvider(adapter)).run_once()
    assert report.legs[0].result is TrackingResult.FILL_RECORDED
    final = await repo.get_leg(USER, LEG)
    assert final.status is LegStatus.FILLED


async def test_resend_still_refuses_a_close_leg(engine_store) -> None:
    repo = engine_store.repo
    await _store_close(repo)
    await repo.apply_event(
        LEG,
        AttemptStarted(
            sequence=1,
            attempt_no=1,
            not_before_lookup_ms=NOW + 1_000,
            claim_id="claimr",
        ),
        NOW,
    )
    await repo.apply_event(
        LEG,
        AdapterRejected(sequence=2, attempt_no=1, reason="ExchangeRejected"),
        NOW,
    )
    adapter = ResendAdapter()
    provider = FakeProvider(default=adapter)
    clock = FakeClock(NOW)
    service = ResendService(
        repo,
        make_executor(repo, provider, clock=clock, presend_checker=ClosePreSendChecker()),
        provider,
        FakePreflight(),
        clock,
        FakeSleeper(),
        ResendConfig(),
        pause_gate=AllowAllGate(),
    )
    # The retry of a failed close is a new close action, not a re-send.
    result = await service.resend(USER, LEG)
    assert result.code is ResendCode.KIND_NOT_SUPPORTED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.REJECTED


async def test_close_logs_omit_sizes_prices_and_ids(engine_store, caplog) -> None:
    repo = engine_store.repo
    await _store_close(repo)
    adapter = ScriptedClose()
    derived = derive_client_order_id(REQUEST, LEG, 1)
    with caplog.at_level(logging.INFO):
        await _executor(repo, adapter).execute_stored_action(USER, REQUEST)
    text = caplog.text
    assert derived not in text
    assert USER not in text
    assert "12.5" not in text
    assert "oid-1" not in text
    assert "50" not in text or "max_slippage" not in text
