"""SET_LEVERAGE send. SIMULATED fakes only. No network."""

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
    pending_exec_leg,
    store_action,
)
from tests.engine.recovery_support import fake_exchange
from tests.engine.test_executor_crash import _lookup_margin_delays
from tests.engine.test_resend import FakePreflight, ResendAdapter
from tests.pause_support import AllowAllGate

from pluri_api.domain.enums import (
    ExchangeEnvironment,
    MarginMode,
    OrderSide,
    OrderType,
    RequestType,
    TimeInForce,
)
from pluri_api.domain.errors import (
    ExchangeRejected,
    NotSupported,
    UnknownOutcome,
    ValidationFailed,
)
from pluri_api.domain.models import LeverageSetting, OrderIntent
from pluri_api.engine.enums import ActionStatus, LegStatus
from pluri_api.engine.executor import (
    CancelAllAdapter,
    CancelOrderAdapter,
    ClosePositionAdapter,
    PlaceOrderAdapter,
    ResultCode,
    SetLeverageAdapter,
)
from pluri_api.engine.models import Action, AdapterRejected, AttemptStarted
from pluri_api.engine.presend import SetLeverageChecker
from pluri_api.engine.resend import ResendCode, ResendConfig, ResendService
from pluri_api.engine.serialization import event_from_payload
from pluri_api.engine.specs import SetLeverageSpec
from pluri_api.exchanges.session import AdapterSession

REQUEST = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaa21")
LEG = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbb21")
LEG2 = UUID("cccccccc-cccc-cccc-cccc-cccccccccc21")
LEG3 = UUID("dddddddd-dddd-dddd-dddd-dddddddddd21")


def _session(account_ref: str = "acct-1") -> AdapterSession:
    return AdapterSession(
        account_ref=account_ref,
        exchange_code="fake",
        environment=ExchangeEnvironment.TESTNET,
        secrets={"api_key": SecretStr("test-only-secret")},
    )


def _market(account_ref: str = "acct-1") -> OrderIntent:
    return OrderIntent.model_validate(
        {
            "client_order_id": "openpos",
            "instrument": fake_instrument(),
            "order_side": OrderSide.BUY,
            "order_type": OrderType.MARKET,
            "quantity": Decimal("1"),
            "limit_price": None,
            "time_in_force": TimeInForce.IOC,
            "reduce_only": False,
        }
    )


def _resting(symbol: str = "FAKE-AAA", client_order_id: str = "rest1") -> OrderIntent:
    instrument = fake_instrument()
    if symbol != "FAKE-AAA":
        instrument = instrument.model_copy(
            update={"canonical_symbol": symbol, "venue_symbol": symbol}
        )
    return OrderIntent.model_validate(
        {
            "client_order_id": client_order_id,
            "instrument": instrument,
            "order_side": OrderSide.BUY,
            "order_type": OrderType.LIMIT,
            "quantity": Decimal("1"),
            "limit_price": Decimal("12.5"),
            "time_in_force": TimeInForce.GTC,
            "reduce_only": False,
        }
    )


class RecordingLeverage:
    """TEST ONLY. Records set_leverage and refuses place, close or cancel."""

    def __init__(self, inner) -> None:
        self.inner = inner
        self.set_calls: list[dict[str, object]] = []

    async def get_positions(self, session):
        return await self.inner.get_positions(session)

    async def get_open_orders(self, session):
        return await self.inner.get_open_orders(session)

    async def get_leverage(self, session, instrument):
        return await self.inner.get_leverage(session, instrument)

    async def set_leverage(self, session, instrument, leverage, margin_mode):
        self.set_calls.append(
            {
                "instrument": instrument.canonical_symbol,
                "leverage": leverage,
                "margin_mode": margin_mode,
            }
        )
        return await self.inner.set_leverage(session, instrument, leverage, margin_mode)

    async def place_order(self, *args, **kwargs):
        del args, kwargs
        raise AssertionError("leverage must not call place_order")

    async def close_position(self, *args, **kwargs):
        del args, kwargs
        raise AssertionError("leverage must not call close_position")

    async def cancel_order(self, *args, **kwargs):
        del args, kwargs
        raise AssertionError("leverage must not call cancel_order")

    async def cancel_all(self, *args, **kwargs):
        del args, kwargs
        raise AssertionError("leverage must not call cancel_all")


class ScriptedLeverage:
    """TEST ONLY. Scripted reads and set_leverage."""

    def __init__(
        self,
        *,
        live: LeverageSetting | None = None,
        set_error: BaseException | None = None,
        positions: list[object] | None = None,
        orders: list[object] | None = None,
        read_error: BaseException | None = None,
    ) -> None:
        self.live = live or LeverageSetting(leverage=1, margin_mode=MarginMode.CROSS)
        self.set_error = set_error
        self.positions = [] if positions is None else positions
        self.orders = [] if orders is None else orders
        self.read_error = read_error
        self.set_calls: list[tuple[object, int, object]] = []
        self.reads = 0

    async def get_positions(self, session):
        del session
        self.reads += 1
        if self.read_error is not None:
            raise self.read_error
        return list(self.positions)

    async def get_open_orders(self, session):
        del session
        self.reads += 1
        if self.read_error is not None:
            raise self.read_error
        return list(self.orders)

    async def get_leverage(self, session, instrument):
        del session, instrument
        self.reads += 1
        if self.read_error is not None:
            raise self.read_error
        return self.live

    async def set_leverage(self, session, instrument, leverage, margin_mode):
        del session
        self.set_calls.append((instrument, leverage, margin_mode))
        if self.set_error is not None:
            raise self.set_error
        return None


async def _store(repo, request_id=REQUEST, legs=None, spec=None):
    used = legs or (pending_exec_leg(request_id=request_id, leg_id=LEG),)
    if spec is None:
        await store_action(repo, request_id, used, kind=RequestType.SET_LEVERAGE)
        return
    specs = {leg.leg_id: spec for leg in used}
    await repo.create_action(
        USER,
        Action(request_id=request_id, legs=used),
        RequestType.SET_LEVERAGE,
        "fp-exec",
        NOW,
        specs,
    )


def _executor(repo, adapter):
    return make_executor(
        repo,
        FakeProvider(default=adapter),
        leverage_checker=SetLeverageChecker(),
    )


def test_leverage_port_cannot_place_close_or_cancel() -> None:
    assert "place_order" not in SetLeverageAdapter.__dict__
    assert "close_position" not in SetLeverageAdapter.__dict__
    assert "cancel_order" not in SetLeverageAdapter.__dict__
    assert "cancel_all" not in SetLeverageAdapter.__dict__
    assert "set_leverage" not in PlaceOrderAdapter.__dict__
    assert "set_leverage" not in ClosePositionAdapter.__dict__
    assert "set_leverage" not in CancelOrderAdapter.__dict__
    assert "set_leverage" not in CancelAllAdapter.__dict__


async def test_happy_set_leverage_uses_exact_args(engine_store) -> None:
    repo = engine_store.repo
    await _store(repo)
    exchange = fake_exchange()
    adapter = RecordingLeverage(exchange)
    report = await _executor(repo, adapter).execute_stored_action(USER, REQUEST)
    assert report.legs[0].result is ResultCode.SENT_RECORDED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.DONE
    assert adapter.set_calls == [
        {"instrument": "FAKE-AAA", "leverage": 5, "margin_mode": MarginMode.CROSS}
    ]
    live = await exchange.get_leverage(_session(), fake_instrument())
    assert live == LeverageSetting(leverage=5, margin_mode=MarginMode.CROSS)


async def test_open_position_is_refused_with_zero_sets(engine_store) -> None:
    repo = engine_store.repo
    await _store(repo)
    exchange = fake_exchange()
    await exchange.place_order(_session(), _market())
    adapter = RecordingLeverage(exchange)
    report = await _executor(repo, adapter).execute_stored_action(USER, REQUEST)
    assert report.legs[0].result is ResultCode.PRESEND_REFUSED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.SKIPPED_INVALID
    assert adapter.set_calls == []
    events = await repo.list_events(USER, LEG)
    assert event_from_payload(events[0].payload).reason == "POSITION_OPEN"


async def test_open_order_same_market_is_refused(engine_store) -> None:
    repo = engine_store.repo
    await _store(repo)
    exchange = fake_exchange()
    await exchange.place_order(_session(), _resting())
    adapter = RecordingLeverage(exchange)
    report = await _executor(repo, adapter).execute_stored_action(USER, REQUEST)
    assert report.legs[0].result is ResultCode.PRESEND_REFUSED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.SKIPPED_INVALID
    assert adapter.set_calls == []
    events = await repo.list_events(USER, LEG)
    assert event_from_payload(events[0].payload).reason == "OPEN_ORDERS"


async def test_open_order_other_market_does_not_block(engine_store) -> None:
    repo = engine_store.repo
    await _store(repo)
    exchange = fake_exchange()
    exchange.set_price("FAKE-BBB", Decimal("100"), Decimal("0"))
    await exchange.place_order(_session(), _resting("FAKE-BBB", "other1"))
    adapter = RecordingLeverage(exchange)
    report = await _executor(repo, adapter).execute_stored_action(USER, REQUEST)
    assert report.legs[0].result is ResultCode.SENT_RECORDED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.DONE
    assert len(adapter.set_calls) == 1


async def test_already_set_is_refused_not_success(engine_store) -> None:
    repo = engine_store.repo
    await _store(repo)
    exchange = fake_exchange()
    await exchange.set_leverage(_session(), fake_instrument(), 5, MarginMode.CROSS)
    adapter = RecordingLeverage(exchange)
    report = await _executor(repo, adapter).execute_stored_action(USER, REQUEST)
    assert report.legs[0].result is ResultCode.PRESEND_REFUSED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.SKIPPED_INVALID
    assert adapter.set_calls == []
    events = await repo.list_events(USER, LEG)
    assert event_from_payload(events[0].payload).reason == "ALREADY_SET"


async def test_read_failure_leaves_the_leg_pending(engine_store) -> None:
    repo = engine_store.repo
    await _store(repo)
    adapter = ScriptedLeverage(read_error=TimeoutError("late"))
    report = await _executor(repo, adapter).execute_stored_action(USER, REQUEST)
    assert report.legs[0].result is ResultCode.CHECK_UNAVAILABLE
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.PENDING
    assert stored.attempts == ()
    assert adapter.set_calls == []
    assert await repo.list_events(USER, LEG) == []


async def test_missing_leverage_checker_is_kind_not_supported(engine_store) -> None:
    repo = engine_store.repo
    await _store(repo)
    adapter = ScriptedLeverage()
    report = await make_executor(repo, FakeProvider(default=adapter)).execute_stored_action(
        USER, REQUEST
    )
    assert report.legs[0].result is ResultCode.KIND_NOT_SUPPORTED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.PENDING
    assert adapter.set_calls == []
    assert adapter.reads == 0


async def test_exchange_rejected_is_shown_and_not_retried(engine_store) -> None:
    repo = engine_store.repo
    await _store(repo)
    adapter = ScriptedLeverage(set_error=ExchangeRejected("no", "LEV", "hidden"))
    executor = _executor(repo, adapter)
    report = await executor.execute_stored_action(USER, REQUEST)
    assert report.legs[0].result is ResultCode.REFUSED_RECORDED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.REJECTED
    again = await executor.execute_stored_action(USER, REQUEST)
    assert again.legs[0].result is ResultCode.SKIPPED_NOT_PENDING
    assert len(adapter.set_calls) == 1


async def test_isolated_not_supported_is_not_sent(engine_store) -> None:
    repo = engine_store.repo
    spec = SetLeverageSpec(
        instrument=fake_instrument(),
        leverage=5,
        margin_mode=MarginMode.ISOLATED,
    )
    await _store(repo, spec=spec)
    adapter = ScriptedLeverage(set_error=NotSupported("set_leverage"))
    report = await _executor(repo, adapter).execute_stored_action(USER, REQUEST)
    assert report.legs[0].result is ResultCode.NOT_SENT_RECORDED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.FAILED_NOT_SENT
    assert len(adapter.set_calls) == 1


@pytest.mark.parametrize(
    "error",
    [UnknownOutcome("unclear"), TimeoutError("late"), ValidationFailed("no")],
)
async def test_unclear_and_unproven_errors_are_unclear(engine_store, error) -> None:
    repo = engine_store.repo
    await _store(repo)
    adapter = ScriptedLeverage(set_error=error)
    report = await _executor(repo, adapter).execute_stored_action(USER, REQUEST)
    assert report.legs[0].result is ResultCode.UNCLEAR_RECORDED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.UNCLEAR
    assert len(adapter.set_calls) == 1


async def test_crash_after_claim_never_sets_twice(engine_store) -> None:
    adapter = ScriptedLeverage()
    wrapped = FaultRepo(engine_store.repo)
    await _store(wrapped)
    wrapped.crash_after_started = True
    executor = _executor(wrapped, adapter)
    with pytest.raises(CrashNow):
        await executor.execute_stored_action(USER, REQUEST)
    restarted = engine_store.restart()
    stored = await restarted.get_leg(USER, LEG)
    assert stored.status is LegStatus.SENDING
    assert adapter.set_calls == []
    again = _executor(restarted, adapter)
    report = await again.execute_stored_action(USER, REQUEST)
    assert adapter.set_calls == []
    assert report.legs[0].result is ResultCode.SKIPPED_NOT_PENDING


async def test_leverage_crash_inside_adapter_keeps_lookup_margin(engine_store) -> None:
    for delay in _lookup_margin_delays(engine_store.name):
        clock = FakeClock(NOW)
        adapter = ScriptedLeverage(set_error=CrashNow())
        wrapped = FaultRepo(engine_store.repo)
        wrapped.clock = clock
        wrapped.advance_clock_after_started_ms = delay
        request_id = UUID(int=delay + 400)
        leg_id = UUID(int=delay + 40_000)
        await store_action(
            wrapped,
            request_id,
            (pending_exec_leg(request_id=request_id, leg_id=leg_id),),
            kind=RequestType.SET_LEVERAGE,
        )
        executor = make_executor(
            wrapped,
            FakeProvider(default=adapter),
            clock=clock,
            leverage_checker=SetLeverageChecker(),
        )
        with pytest.raises(CrashNow):
            await executor.execute_stored_action(USER, request_id)
        stored = await wrapped.get_leg(USER, leg_id)
        assert adapter.set_calls
        assert stored.attempts[-1].not_before_lookup_ms >= NOW + 18_000
        adapter.set_calls.clear()


async def test_two_executes_send_one_set_per_leg(engine_store) -> None:
    repo = engine_store.repo
    await _store(repo)
    first = ScriptedLeverage()
    second = ScriptedLeverage()
    reports = await asyncio.gather(
        _executor(repo, first).execute_stored_action(USER, REQUEST),
        _executor(repo, second).execute_stored_action(USER, REQUEST),
    )
    assert len(first.set_calls) + len(second.set_calls) == 1
    codes = {reports[0].legs[0].result, reports[1].legs[0].result}
    assert ResultCode.SENT_RECORDED in codes


async def test_three_accounts_two_refused_one_done(engine_store) -> None:
    repo = engine_store.repo
    legs = (
        pending_exec_leg(request_id=REQUEST, leg_id=LEG, account_ref="acct-1"),
        pending_exec_leg(request_id=REQUEST, leg_id=LEG2, account_ref="acct-2"),
        pending_exec_leg(request_id=REQUEST, leg_id=LEG3, account_ref="acct-3"),
    )
    await _store(repo, legs=legs)
    exchange = fake_exchange()
    await exchange.place_order(_session("acct-1"), _market())
    await exchange.place_order(_session("acct-2"), _resting())
    adapters = {
        "acct-1": RecordingLeverage(exchange),
        "acct-2": RecordingLeverage(exchange),
        "acct-3": RecordingLeverage(exchange),
    }
    report = await make_executor(
        repo,
        FakeProvider(adapters=adapters),
        leverage_checker=SetLeverageChecker(),
    ).execute_stored_action(USER, REQUEST)
    by_id = {item.leg.leg_id: item for item in report.legs}
    assert by_id[LEG].result is ResultCode.PRESEND_REFUSED
    assert by_id[LEG].leg.status is LegStatus.SKIPPED_INVALID
    assert by_id[LEG2].result is ResultCode.PRESEND_REFUSED
    assert by_id[LEG2].leg.status is LegStatus.SKIPPED_INVALID
    assert by_id[LEG3].result is ResultCode.SENT_RECORDED
    assert by_id[LEG3].leg.status is LegStatus.DONE
    assert adapters["acct-1"].set_calls == []
    assert adapters["acct-2"].set_calls == []
    assert len(adapters["acct-3"].set_calls) == 1
    assert report.action_status is ActionStatus.COMPLETED_WITH_FAILURES


async def test_caller_cancel_does_not_lose_the_leverage_outcome(engine_store) -> None:
    repo = engine_store.repo
    legs = (
        pending_exec_leg(request_id=REQUEST, leg_id=LEG, account_ref="acct-1"),
        pending_exec_leg(request_id=REQUEST, leg_id=LEG2, account_ref="acct-2"),
    )
    await _store(repo, legs=legs)
    started = asyncio.Event()
    gate = asyncio.Event()

    class SlowLeverage(ScriptedLeverage):
        async def set_leverage(self, *args, **kwargs):
            started.set()
            await gate.wait()
            return await super().set_leverage(*args, **kwargs)

    slow = SlowLeverage()
    fast = ScriptedLeverage()
    provider = FakeProvider(adapters={"acct-1": slow, "acct-2": fast})
    executor = make_executor(repo, provider, leverage_checker=SetLeverageChecker())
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


async def test_resend_still_refuses_set_leverage(engine_store) -> None:
    repo = engine_store.repo
    await _store(repo)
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
        make_executor(
            repo,
            provider,
            clock=clock,
            leverage_checker=SetLeverageChecker(),
        ),
        provider,
        FakePreflight(),
        clock,
        FakeSleeper(),
        ResendConfig(),
        pause_gate=AllowAllGate(),
    )
    result = await service.resend(USER, LEG)
    assert result.code is ResendCode.KIND_NOT_SUPPORTED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.REJECTED


async def test_leverage_logs_omit_values_and_ids(engine_store, caplog) -> None:
    repo = engine_store.repo
    await _store(repo)
    adapter = ScriptedLeverage()
    with caplog.at_level(logging.INFO):
        await _executor(repo, adapter).execute_stored_action(USER, REQUEST)
    text = caplog.text
    assert USER not in text
    assert "FAKE-AAA" not in text
    assert "CROSS" not in text
    assert "leverage" not in text.lower()
    events = await repo.list_events(USER, LEG)
    assert sum(1 for row in events if row.event_type == "AttemptStarted") == 1
