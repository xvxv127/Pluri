"""CANCEL and CANCEL_ALL send. SIMULATED fakes only. No network."""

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
    store_action,
)
from tests.engine.recovery_support import fake_exchange
from tests.engine.test_executor_crash import _lookup_margin_delays
from tests.engine.test_resend import FakePreflight, ResendAdapter
from tests.pause_support import AllowAllGate

from pluri_api.domain.enums import (
    CancelOutcome,
    ExchangeEnvironment,
    OrderSide,
    OrderStatus,
    OrderType,
    RequestType,
    TimeInForce,
)
from pluri_api.domain.errors import (
    ExchangeDown,
    ExchangeRejected,
    NotSupported,
    RateLimited,
    UnknownOutcome,
    ValidationFailed,
)
from pluri_api.domain.ids import derive_client_order_id
from pluri_api.domain.models import CancelAllItem, CancelAllResult, OrderIntent
from pluri_api.engine.enums import ActionStatus, LegStatus
from pluri_api.engine.executor import (
    CancelAllAdapter,
    CancelOrderAdapter,
    ClosePositionAdapter,
    PlaceOrderAdapter,
    ResultCode,
)
from pluri_api.engine.models import AdapterRejected, AttemptStarted
from pluri_api.engine.presend import CancelAllPreSendChecker, CancelPreSendChecker
from pluri_api.engine.resend import ResendCode, ResendConfig, ResendService
from pluri_api.engine.serialization import event_from_payload
from pluri_api.engine.specs import CancelAllSpec
from pluri_api.exchanges.fake import FaultKind, FaultPlan
from pluri_api.exchanges.session import AdapterSession

REQUEST = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaa10")
LEG = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbb10")
LEG2 = UUID("cccccccc-cccc-cccc-cccc-cccccccccc10")
LEG3 = UUID("dddddddd-dddd-dddd-dddd-dddddddddd10")
TARGET = "target1"


def _session(account_ref: str = "acct-1") -> AdapterSession:
    return AdapterSession(
        account_ref=account_ref,
        exchange_code="fake",
        environment=ExchangeEnvironment.TESTNET,
        secrets={"api_key": SecretStr("test-only-secret")},
    )


def _resting_intent(client_order_id: str = TARGET) -> OrderIntent:
    return OrderIntent.model_validate(
        {
            "client_order_id": client_order_id,
            "instrument": fake_instrument(),
            "order_side": OrderSide.BUY,
            "order_type": OrderType.LIMIT,
            "quantity": Decimal("1"),
            "limit_price": Decimal("12.5"),
            "time_in_force": TimeInForce.GTC,
            "reduce_only": False,
        }
    )


async def _place_resting(adapter, account_ref: str = "acct-1", client_id: str = TARGET) -> None:
    await adapter.place_order(_session(account_ref), _resting_intent(client_id))


def _target_order(status: OrderStatus, filled: Decimal = Decimal("0")) -> object:
    return make_order(_resting_intent(), status=status, filled=filled)


class RecordingCancel:
    """TEST ONLY. Records cancel calls and refuses place or close."""

    def __init__(self, inner) -> None:
        self.inner = inner
        self.cancel_calls: list[dict[str, object]] = []
        self.cancel_all_calls: list[object] = []
        self.lookups: list[str] = []
        self.place_calls = 0
        self.close_calls = 0

    async def get_order_by_client_id(self, session, instrument, client_order_id):
        self.lookups.append(client_order_id)
        return await self.inner.get_order_by_client_id(session, instrument, client_order_id)

    async def get_open_orders(self, session):
        return await self.inner.get_open_orders(session)

    async def cancel_order(self, session, instrument, client_order_id):
        self.cancel_calls.append(
            {
                "instrument": instrument.canonical_symbol,
                "client_order_id": client_order_id,
            }
        )
        return await self.inner.cancel_order(session, instrument, client_order_id)

    async def cancel_all(self, session, instrument):
        self.cancel_all_calls.append(instrument)
        return await self.inner.cancel_all(session, instrument)

    async def place_order(self, *args, **kwargs):
        del args, kwargs
        self.place_calls += 1
        raise AssertionError("cancel must not call place_order")

    async def close_position(self, *args, **kwargs):
        del args, kwargs
        self.close_calls += 1
        raise AssertionError("cancel must not call close_position")


class ScriptedCancel:
    """TEST ONLY. Scripted lookup and cancel_order."""

    def __init__(
        self,
        found: object | None = None,
        *,
        lookup_error: BaseException | None = None,
        cancel_error: BaseException | None = None,
        cancel_result: object | None = None,
    ) -> None:
        self.found = found
        self.lookup_error = lookup_error
        self.cancel_error = cancel_error
        self.cancel_result = cancel_result
        self.cancel_calls: list[str] = []
        self.lookups: list[str] = []

    async def get_order_by_client_id(self, session, instrument, client_order_id):
        del session, instrument
        self.lookups.append(client_order_id)
        if self.lookup_error is not None:
            raise self.lookup_error
        return self.found

    async def cancel_order(self, session, instrument, client_order_id):
        del session, instrument
        self.cancel_calls.append(client_order_id)
        if self.cancel_error is not None:
            raise self.cancel_error
        if self.cancel_result is not None:
            return self.cancel_result
        return _target_order(OrderStatus.CANCELLED)

    async def place_order(self, *args, **kwargs):
        del args, kwargs
        raise AssertionError("cancel must not call place_order")

    async def close_position(self, *args, **kwargs):
        del args, kwargs
        raise AssertionError("cancel must not call close_position")


class ScriptedCancelAll:
    """TEST ONLY. Scripted open-order read and cancel_all."""

    def __init__(
        self,
        orders: list[object] | None = None,
        *,
        read_error: BaseException | None = None,
        cancel_error: BaseException | None = None,
        result: CancelAllResult | None = None,
    ) -> None:
        self.orders = orders if orders is not None else [_target_order(OrderStatus.OPEN)]
        self.read_error = read_error
        self.cancel_error = cancel_error
        self.result = result
        self.cancel_all_calls: list[object] = []
        self.reads = 0

    async def get_open_orders(self, session):
        del session
        self.reads += 1
        if self.read_error is not None:
            raise self.read_error
        return list(self.orders)

    async def cancel_all(self, session, instrument):
        del session
        self.cancel_all_calls.append(instrument)
        if self.cancel_error is not None:
            raise self.cancel_error
        if self.result is not None:
            return self.result
        return CancelAllResult(
            items=[
                CancelAllItem.model_validate(
                    {
                        "exchange_order_id": "oid-1",
                        "client_order_id": TARGET,
                        "instrument": fake_instrument(),
                        "outcome": CancelOutcome.CANCELLED,
                        "conclusive_after_ms": None,
                        "reason": None,
                    }
                )
            ],
            local_unresolved=False,
        )

    async def place_order(self, *args, **kwargs):
        del args, kwargs
        raise AssertionError("cancel-all must not call place_order")

    async def close_position(self, *args, **kwargs):
        del args, kwargs
        raise AssertionError("cancel-all must not call close_position")


def _item(outcome: CancelOutcome, oid: str = "oid-1") -> CancelAllItem:
    return CancelAllItem.model_validate(
        {
            "exchange_order_id": oid,
            "client_order_id": TARGET,
            "instrument": fake_instrument(),
            "outcome": outcome,
            "conclusive_after_ms": NOW + 18_000 if outcome is CancelOutcome.UNKNOWN else None,
            "reason": None,
        }
    )


async def _store_cancel(repo, request_id=REQUEST, legs=None):
    used = legs or (pending_exec_leg(request_id=request_id, leg_id=LEG),)
    await store_action(repo, request_id, used, kind=RequestType.CANCEL)


async def _store_cancel_all(repo, request_id=REQUEST, legs=None, spec=None):
    used = legs or (pending_exec_leg(request_id=request_id, leg_id=LEG),)
    if spec is None:
        await store_action(repo, request_id, used, kind=RequestType.CANCEL_ALL)
        return
    from pluri_api.engine.models import Action

    specs = {leg.leg_id: spec for leg in used}
    await repo.create_action(
        USER,
        Action(request_id=request_id, legs=used),
        RequestType.CANCEL_ALL,
        "fp-exec",
        NOW,
        specs,
    )


def _cancel_executor(repo, adapter):
    return make_executor(
        repo,
        FakeProvider(default=adapter),
        cancel_checker=CancelPreSendChecker(),
    )


def _cancel_all_executor(repo, adapter):
    return make_executor(
        repo,
        FakeProvider(default=adapter),
        cancel_all_checker=CancelAllPreSendChecker(),
    )


def _started_count(events) -> int:
    return sum(1 for row in events if row.event_type == "AttemptStarted")


def test_cancel_ports_cannot_place_or_close() -> None:
    assert "place_order" not in CancelOrderAdapter.__dict__
    assert "close_position" not in CancelOrderAdapter.__dict__
    assert "place_order" not in CancelAllAdapter.__dict__
    assert "close_position" not in CancelAllAdapter.__dict__
    assert "cancel_order" not in PlaceOrderAdapter.__dict__
    assert "cancel_all" not in PlaceOrderAdapter.__dict__
    assert "cancel_order" not in ClosePositionAdapter.__dict__
    assert "cancel_all" not in ClosePositionAdapter.__dict__


async def test_happy_cancel_uses_the_target_client_id(engine_store) -> None:
    repo = engine_store.repo
    await _store_cancel(repo)
    exchange = fake_exchange()
    await _place_resting(exchange)
    adapter = RecordingCancel(exchange)
    report = await _cancel_executor(repo, adapter).execute_stored_action(USER, REQUEST)
    assert report.legs[0].result is ResultCode.SENT_RECORDED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.DONE
    assert adapter.cancel_calls == [
        {"instrument": "FAKE-AAA", "client_order_id": TARGET}
    ]
    derived = derive_client_order_id(REQUEST, LEG, 1)
    assert derived not in adapter.lookups
    assert adapter.lookups == [TARGET]
    assert adapter.place_calls == 0
    assert adapter.close_calls == 0


async def test_target_filled_first_is_rejected_and_never_retried(engine_store) -> None:
    repo = engine_store.repo
    await _store_cancel(repo)
    plan = FaultPlan()
    plan.arm("cancel_order", 1, FaultKind.FILL_BEFORE_CANCEL_RACE)
    exchange = fake_exchange()
    exchange._plan = plan
    await _place_resting(exchange)
    adapter = RecordingCancel(exchange)
    executor = _cancel_executor(repo, adapter)
    report = await executor.execute_stored_action(USER, REQUEST)
    assert report.legs[0].result is ResultCode.REFUSED_RECORDED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.REJECTED
    assert stored.attempts[-1].reason == "TARGET_NOT_CANCELLED"
    again = await executor.execute_stored_action(USER, REQUEST)
    assert again.legs[0].result is ResultCode.SKIPPED_NOT_PENDING
    assert len(adapter.cancel_calls) == 1


async def test_already_final_target_is_skipped_with_zero_cancels(engine_store) -> None:
    repo = engine_store.repo
    await _store_cancel(repo)
    exchange = fake_exchange()
    await _place_resting(exchange)
    await exchange.cancel_order(_session(), fake_instrument(), TARGET)
    adapter = RecordingCancel(exchange)
    report = await _cancel_executor(repo, adapter).execute_stored_action(USER, REQUEST)
    assert report.legs[0].result is ResultCode.PRESEND_REFUSED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.SKIPPED_INVALID
    assert stored.attempts == ()
    assert adapter.cancel_calls == []
    events = await repo.list_events(USER, LEG)
    assert events[0].event_type == "PreflightFailed"


async def test_missing_target_is_refused_and_not_sent(engine_store) -> None:
    repo = engine_store.repo
    await _store_cancel(repo)
    adapter = ScriptedCancel(found=None)
    report = await _cancel_executor(repo, adapter).execute_stored_action(USER, REQUEST)
    assert report.legs[0].result is ResultCode.PRESEND_REFUSED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.SKIPPED_INVALID
    assert adapter.cancel_calls == []
    events = await repo.list_events(USER, LEG)
    assert event_from_payload(events[0].payload).reason == "TARGET_NOT_FOUND"


async def test_lookup_failure_leaves_the_cancel_pending(engine_store) -> None:
    repo = engine_store.repo
    await _store_cancel(repo)
    adapter = ScriptedCancel(lookup_error=TimeoutError("late"))
    report = await _cancel_executor(repo, adapter).execute_stored_action(USER, REQUEST)
    assert report.legs[0].result is ResultCode.CHECK_UNAVAILABLE
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.PENDING
    assert stored.attempts == ()
    assert adapter.cancel_calls == []
    assert await repo.list_events(USER, LEG) == []


async def test_cancel_order_unclear_is_recorded(engine_store) -> None:
    repo = engine_store.repo
    await _store_cancel(repo)
    adapter = ScriptedCancel(
        found=_target_order(OrderStatus.OPEN),
        cancel_error=UnknownOutcome("unclear"),
    )
    report = await _cancel_executor(repo, adapter).execute_stored_action(USER, REQUEST)
    assert report.legs[0].result is ResultCode.UNCLEAR_RECORDED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.UNCLEAR
    assert len(adapter.cancel_calls) == 1


@pytest.mark.parametrize(
    "error",
    [ValidationFailed("no"), ExchangeDown("down"), RateLimited("slow"), TimeoutError("late")],
)
async def test_cancel_order_unproven_errors_are_unclear(engine_store, error) -> None:
    repo = engine_store.repo
    await _store_cancel(repo)
    adapter = ScriptedCancel(
        found=_target_order(OrderStatus.OPEN),
        cancel_error=error,
    )
    report = await _cancel_executor(repo, adapter).execute_stored_action(USER, REQUEST)
    assert report.legs[0].result is ResultCode.UNCLEAR_RECORDED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.UNCLEAR


async def test_cancel_exchange_rejected_is_shown(engine_store) -> None:
    repo = engine_store.repo
    await _store_cancel(repo)
    adapter = ScriptedCancel(
        found=_target_order(OrderStatus.OPEN),
        cancel_error=ExchangeRejected("no", "CANCEL", "hidden"),
    )
    report = await _cancel_executor(repo, adapter).execute_stored_action(USER, REQUEST)
    assert report.legs[0].result is ResultCode.REFUSED_RECORDED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.REJECTED


async def test_missing_cancel_checker_is_kind_not_supported(engine_store) -> None:
    repo = engine_store.repo
    await _store_cancel(repo)
    adapter = ScriptedCancel(found=_target_order(OrderStatus.OPEN))
    report = await make_executor(repo, FakeProvider(default=adapter)).execute_stored_action(
        USER, REQUEST
    )
    assert report.legs[0].result is ResultCode.KIND_NOT_SUPPORTED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.PENDING
    assert adapter.cancel_calls == []
    assert adapter.lookups == []


async def test_crash_after_claim_never_cancels_twice(engine_store) -> None:
    adapter = ScriptedCancel(found=_target_order(OrderStatus.OPEN))
    wrapped = FaultRepo(engine_store.repo)
    await _store_cancel(wrapped)
    wrapped.crash_after_started = True
    executor = _cancel_executor(wrapped, adapter)
    with pytest.raises(CrashNow):
        await executor.execute_stored_action(USER, REQUEST)
    restarted = engine_store.restart()
    stored = await restarted.get_leg(USER, LEG)
    assert stored.status is LegStatus.SENDING
    assert adapter.cancel_calls == []
    again = _cancel_executor(restarted, adapter)
    report = await again.execute_stored_action(USER, REQUEST)
    assert adapter.cancel_calls == []
    assert report.legs[0].result is ResultCode.SKIPPED_NOT_PENDING


async def test_cancel_crash_inside_adapter_keeps_lookup_margin(engine_store) -> None:
    for delay in _lookup_margin_delays(engine_store.name):
        clock = FakeClock(NOW)
        adapter = ScriptedCancel(
            found=_target_order(OrderStatus.OPEN),
            cancel_error=CrashNow(),
        )
        wrapped = FaultRepo(engine_store.repo)
        wrapped.clock = clock
        wrapped.advance_clock_after_started_ms = delay
        request_id = UUID(int=delay + 200)
        leg_id = UUID(int=delay + 30_000)
        await store_action(
            wrapped,
            request_id,
            (pending_exec_leg(request_id=request_id, leg_id=leg_id),),
            kind=RequestType.CANCEL,
        )
        executor = make_executor(
            wrapped,
            FakeProvider(default=adapter),
            clock=clock,
            cancel_checker=CancelPreSendChecker(),
        )
        with pytest.raises(CrashNow):
            await executor.execute_stored_action(USER, request_id)
        stored = await wrapped.get_leg(USER, leg_id)
        assert adapter.cancel_calls
        assert stored.attempts[-1].not_before_lookup_ms >= NOW + 18_000
        adapter.cancel_calls.clear()


async def test_two_executes_send_one_cancel_per_leg(engine_store) -> None:
    repo = engine_store.repo
    await _store_cancel(repo)
    first = ScriptedCancel(found=_target_order(OrderStatus.OPEN))
    second = ScriptedCancel(found=_target_order(OrderStatus.OPEN))
    reports = await asyncio.gather(
        _cancel_executor(repo, first).execute_stored_action(USER, REQUEST),
        _cancel_executor(repo, second).execute_stored_action(USER, REQUEST),
    )
    assert len(first.cancel_calls) + len(second.cancel_calls) == 1
    codes = {reports[0].legs[0].result, reports[1].legs[0].result}
    assert ResultCode.SENT_RECORDED in codes


async def test_happy_cancel_all_whole_account(engine_store) -> None:
    repo = engine_store.repo
    await _store_cancel_all(repo)
    exchange = fake_exchange()
    await _place_resting(exchange)
    adapter = RecordingCancel(exchange)
    report = await _cancel_all_executor(repo, adapter).execute_stored_action(USER, REQUEST)
    assert report.legs[0].result is ResultCode.SENT_RECORDED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.DONE
    assert adapter.cancel_all_calls == [None]
    assert adapter.place_calls == 0


async def test_happy_cancel_all_one_market(engine_store) -> None:
    repo = engine_store.repo
    spec = CancelAllSpec(exchange_code="fake", instrument=fake_instrument())
    await _store_cancel_all(repo, spec=spec)
    exchange = fake_exchange()
    await _place_resting(exchange)
    adapter = RecordingCancel(exchange)
    report = await _cancel_all_executor(repo, adapter).execute_stored_action(USER, REQUEST)
    assert report.legs[0].result is ResultCode.SENT_RECORDED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.DONE
    assert len(adapter.cancel_all_calls) == 1
    assert adapter.cancel_all_calls[0].canonical_symbol == "FAKE-AAA"


async def test_empty_book_is_skipped_with_zero_cancel_all(engine_store) -> None:
    repo = engine_store.repo
    await _store_cancel_all(repo)
    adapter = ScriptedCancelAll(orders=[])
    report = await _cancel_all_executor(repo, adapter).execute_stored_action(USER, REQUEST)
    assert report.legs[0].result is ResultCode.PRESEND_REFUSED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.SKIPPED_INVALID
    assert adapter.cancel_all_calls == []
    events = await repo.list_events(USER, LEG)
    assert event_from_payload(events[0].payload).reason == "NO_OPEN_ORDERS"


async def test_unsupported_open_order_leaves_cancel_all_pending(engine_store) -> None:
    repo = engine_store.repo
    await _store_cancel_all(repo)
    adapter = ScriptedCancelAll(read_error=NotSupported("get_open_orders"))
    report = await _cancel_all_executor(repo, adapter).execute_stored_action(USER, REQUEST)
    assert report.legs[0].result is ResultCode.CHECK_UNAVAILABLE
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.PENDING
    assert adapter.cancel_all_calls == []
    assert await repo.list_events(USER, LEG) == []


@pytest.mark.parametrize(
    ("result", "status", "code"),
    [
        (
            CancelAllResult(items=[], local_unresolved=False),
            LegStatus.DONE,
            ResultCode.SENT_RECORDED,
        ),
        (
            CancelAllResult(
                items=[_item(CancelOutcome.CANCELLED)],
                local_unresolved=False,
            ),
            LegStatus.DONE,
            ResultCode.SENT_RECORDED,
        ),
        (
            CancelAllResult(
                items=[_item(CancelOutcome.UNKNOWN)],
                local_unresolved=False,
            ),
            LegStatus.UNCLEAR,
            ResultCode.UNCLEAR_RECORDED,
        ),
        (
            CancelAllResult(
                items=[_item(CancelOutcome.CANCELLED)],
                local_unresolved=True,
            ),
            LegStatus.UNCLEAR,
            ResultCode.UNCLEAR_RECORDED,
        ),
        (
            CancelAllResult(
                items=[
                    _item(CancelOutcome.CANCELLED, "oid-1"),
                    _item(CancelOutcome.REJECTED, "oid-2"),
                ],
                local_unresolved=False,
            ),
            LegStatus.REJECTED,
            ResultCode.REFUSED_RECORDED,
        ),
        (
            CancelAllResult(
                items=[_item(CancelOutcome.NOT_SENT)],
                local_unresolved=False,
            ),
            LegStatus.REJECTED,
            ResultCode.REFUSED_RECORDED,
        ),
        (
            CancelAllResult(
                items=[_item(CancelOutcome.CANCELLED)],
                local_unresolved=False,
                skipped_unsupported_orders=1,
            ),
            LegStatus.REJECTED,
            ResultCode.REFUSED_RECORDED,
        ),
    ],
)
async def test_cancel_all_result_mapping(engine_store, result, status, code) -> None:
    repo = engine_store.repo
    await _store_cancel_all(repo)
    adapter = ScriptedCancelAll(result=result)
    report = await _cancel_all_executor(repo, adapter).execute_stored_action(USER, REQUEST)
    assert report.legs[0].result is code
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is status
    if status is LegStatus.REJECTED:
        reason = stored.attempts[-1].reason
        assert reason.startswith("PARTIAL_CANCEL")
        assert "unsupported=" in reason
        assert "oid-" not in reason
        assert TARGET not in reason
        assert len(reason) <= 128


async def test_all_cancelled_with_unsupported_left_is_rejected_not_done(
    engine_store,
) -> None:
    repo = engine_store.repo
    await _store_cancel_all(repo)
    result = CancelAllResult(
        items=[_item(CancelOutcome.CANCELLED)],
        local_unresolved=False,
        skipped_unsupported_orders=2,
    )
    adapter = ScriptedCancelAll(result=result)
    report = await _cancel_all_executor(repo, adapter).execute_stored_action(USER, REQUEST)
    assert report.legs[0].result is ResultCode.REFUSED_RECORDED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.REJECTED
    assert stored.status is not LegStatus.DONE
    assert stored.attempts[-1].reason == (
        "PARTIAL_CANCEL cancelled=1 rejected=0 not_sent=0 unsupported=2"
    )


async def test_cancel_all_unknown_outcome_is_unclear(engine_store) -> None:
    repo = engine_store.repo
    await _store_cancel_all(repo)
    adapter = ScriptedCancelAll(cancel_error=UnknownOutcome("unclear"))
    report = await _cancel_all_executor(repo, adapter).execute_stored_action(USER, REQUEST)
    assert report.legs[0].result is ResultCode.UNCLEAR_RECORDED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.UNCLEAR
    assert stored.status is not LegStatus.FAILED_NOT_SENT


@pytest.mark.parametrize(
    "error",
    [ValidationFailed("bad"), ExchangeDown("down"), RateLimited("slow")],
)
async def test_cancel_all_raised_before_send_is_not_sent(engine_store, error) -> None:
    repo = engine_store.repo
    await _store_cancel_all(repo)
    adapter = ScriptedCancelAll(cancel_error=error)
    report = await _cancel_all_executor(repo, adapter).execute_stored_action(USER, REQUEST)
    assert report.legs[0].result is ResultCode.NOT_SENT_RECORDED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.FAILED_NOT_SENT


async def test_cancel_all_timeout_is_unclear(engine_store) -> None:
    repo = engine_store.repo
    await _store_cancel_all(repo)
    adapter = ScriptedCancelAll(cancel_error=TimeoutError("late"))
    report = await _cancel_all_executor(repo, adapter).execute_stored_action(USER, REQUEST)
    assert report.legs[0].result is ResultCode.UNCLEAR_RECORDED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.UNCLEAR


async def test_one_empty_account_does_not_stop_cancel_all(engine_store) -> None:
    repo = engine_store.repo
    legs = (
        pending_exec_leg(request_id=REQUEST, leg_id=LEG, account_ref="acct-1"),
        pending_exec_leg(request_id=REQUEST, leg_id=LEG2, account_ref="acct-2"),
        pending_exec_leg(request_id=REQUEST, leg_id=LEG3, account_ref="acct-3"),
    )
    await _store_cancel_all(repo, legs=legs)
    exchange = fake_exchange()
    await _place_resting(exchange, "acct-1")
    await _place_resting(exchange, "acct-2")
    adapter = RecordingCancel(exchange)
    report = await _cancel_all_executor(repo, adapter).execute_stored_action(USER, REQUEST)
    by_id = {item.leg.leg_id: item for item in report.legs}
    assert by_id[LEG].leg.status is LegStatus.DONE
    assert by_id[LEG2].leg.status is LegStatus.DONE
    assert by_id[LEG3].result is ResultCode.PRESEND_REFUSED
    assert by_id[LEG3].leg.status is LegStatus.SKIPPED_INVALID
    assert len(adapter.cancel_all_calls) == 2
    assert report.action_status is ActionStatus.COMPLETED_WITH_FAILURES


async def test_caller_cancel_does_not_lose_the_cancel_outcome(engine_store) -> None:
    repo = engine_store.repo
    legs = (
        pending_exec_leg(request_id=REQUEST, leg_id=LEG, account_ref="acct-1"),
        pending_exec_leg(request_id=REQUEST, leg_id=LEG2, account_ref="acct-2"),
    )
    await _store_cancel(repo, legs=legs)
    started = asyncio.Event()
    gate = asyncio.Event()

    class SlowCancel(ScriptedCancel):
        async def cancel_order(self, *args, **kwargs):
            started.set()
            await gate.wait()
            return await super().cancel_order(*args, **kwargs)

    slow = SlowCancel(found=_target_order(OrderStatus.OPEN))
    fast = ScriptedCancel(found=_target_order(OrderStatus.OPEN))
    provider = FakeProvider(adapters={"acct-1": slow, "acct-2": fast})
    executor = make_executor(
        repo, provider, cancel_checker=CancelPreSendChecker()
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


@pytest.mark.parametrize("kind", [RequestType.CANCEL, RequestType.CANCEL_ALL])
async def test_resend_still_refuses_cancel_kinds(engine_store, kind) -> None:
    repo = engine_store.repo
    await store_action(
        repo,
        REQUEST,
        (pending_exec_leg(request_id=REQUEST, leg_id=LEG),),
        kind=kind,
    )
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
            cancel_checker=CancelPreSendChecker(),
            cancel_all_checker=CancelAllPreSendChecker(),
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


async def test_set_leverage_stays_kind_not_supported(engine_store) -> None:
    repo = engine_store.repo
    await store_action(
        repo,
        REQUEST,
        (pending_exec_leg(request_id=REQUEST, leg_id=LEG),),
        kind=RequestType.SET_LEVERAGE,
    )
    adapter = ScriptedCancel(found=_target_order(OrderStatus.OPEN))
    report = await make_executor(
        repo,
        FakeProvider(default=adapter),
        cancel_checker=CancelPreSendChecker(),
        cancel_all_checker=CancelAllPreSendChecker(),
    ).execute_stored_action(USER, REQUEST)
    assert report.legs[0].result is ResultCode.KIND_NOT_SUPPORTED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.PENDING
    assert adapter.cancel_calls == []


async def test_cancel_logs_omit_sizes_prices_and_ids(engine_store, caplog) -> None:
    repo = engine_store.repo
    await _store_cancel(repo)
    adapter = ScriptedCancel(found=_target_order(OrderStatus.OPEN))
    derived = derive_client_order_id(REQUEST, LEG, 1)
    with caplog.at_level(logging.INFO):
        await _cancel_executor(repo, adapter).execute_stored_action(USER, REQUEST)
    text = caplog.text
    assert derived not in text
    assert TARGET not in text
    assert USER not in text
    assert "12.5" not in text
    assert "oid-1" not in text
    assert _started_count(await repo.list_events(USER, LEG)) == 1


async def test_missing_cancel_all_checker_is_kind_not_supported(engine_store) -> None:
    repo = engine_store.repo
    await _store_cancel_all(repo)
    adapter = ScriptedCancelAll()
    report = await make_executor(repo, FakeProvider(default=adapter)).execute_stored_action(
        USER, REQUEST
    )
    assert report.legs[0].result is ResultCode.KIND_NOT_SUPPORTED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.PENDING
    assert adapter.cancel_all_calls == []
    assert adapter.reads == 0
