"""Outcome mapping and derived client order id. Parametrised over both stores."""

from decimal import Decimal
from uuid import UUID

import pytest
from tests.engine.executor_support import (
    USER,
    FakeProvider,
    ScriptedAdapter,
    make_executor,
    pending_exec_leg,
    plan_intent,
    store_action,
)

from pluri_api.domain.enums import OrderStatus
from pluri_api.domain.errors import (
    AuthFailed,
    ExchangeDown,
    ExchangeRejected,
    InsufficientMargin,
    NotSupported,
    RateLimited,
    UnknownOutcome,
    ValidationFailed,
)
from pluri_api.domain.ids import derive_client_order_id
from pluri_api.engine.enums import AttemptState, LegStatus
from pluri_api.engine.executor import ResultCode
from pluri_api.engine.machine import fold
from pluri_api.engine.serialization import event_from_payload

REQUEST = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
LEG = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
LEG2 = UUID("cccccccc-cccc-cccc-cccc-cccccccccccc")


async def _ready(engine_store, adapter: ScriptedAdapter):
    repo = engine_store.repo
    await store_action(repo, REQUEST, (pending_exec_leg(request_id=REQUEST, leg_id=LEG),))
    provider = FakeProvider(default=adapter)
    executor = make_executor(repo, provider)
    return repo, adapter, executor


async def _assert_folded(repo, leg) -> None:
    events = [event_from_payload(row.payload) for row in await repo.list_events(USER, LEG)]
    initial = pending_exec_leg(request_id=REQUEST, leg_id=LEG)
    assert fold(initial, events) == leg


@pytest.mark.parametrize(
    ("status", "filled", "leg_status", "attempt_state"),
    [
        (OrderStatus.FILLED, Decimal("1"), LegStatus.FILLED, AttemptState.PLACED),
        (
            OrderStatus.PARTIALLY_FILLED,
            Decimal("0.4"),
            LegStatus.PARTIALLY_FILLED,
            AttemptState.PLACED,
        ),
        (OrderStatus.OPEN, Decimal("0"), LegStatus.OPEN, AttemptState.PLACED),
        (OrderStatus.CANCELLED, Decimal("0"), LegStatus.CANCELLED, AttemptState.PLACED),
        (OrderStatus.EXPIRED, Decimal("0.2"), LegStatus.CANCELLED, AttemptState.PLACED),
        (OrderStatus.REJECTED, Decimal("0"), LegStatus.REJECTED, AttemptState.REJECTED),
        (OrderStatus.UNKNOWN, Decimal("0.4"), LegStatus.UNCLEAR, AttemptState.UNCLEAR),
    ],
)
async def test_place_order_status_mapping(
    engine_store, status, filled, leg_status, attempt_state
) -> None:
    adapter = ScriptedAdapter(status=status, filled=filled)
    repo, adapter, executor = await _ready(engine_store, adapter)
    report = await executor.execute_action(USER, REQUEST, {LEG: plan_intent()})
    item = report.legs[0]
    assert len(adapter.calls) == 1
    assert item.leg.status is leg_status
    assert item.leg.attempts[-1].state is attempt_state
    if status is OrderStatus.UNKNOWN:
        assert item.result is ResultCode.UNCLEAR_RECORDED
    await _assert_folded(repo, item.leg)


async def test_hyperliquid_unknown_partial_fill_maps_to_unclear(engine_store) -> None:
    adapter = ScriptedAdapter(status=OrderStatus.UNKNOWN, filled=Decimal("0.4"))
    repo, adapter, executor = await _ready(engine_store, adapter)
    report = await executor.execute_action(USER, REQUEST, {LEG: plan_intent()})
    item = report.legs[0]
    assert item.result is ResultCode.UNCLEAR_RECORDED
    assert item.leg.status is LegStatus.UNCLEAR
    assert item.leg.attempts[-1].state is AttemptState.UNCLEAR
    assert len(adapter.calls) == 1
    await _assert_folded(repo, item.leg)


@pytest.mark.parametrize(
    ("error", "result", "leg_status", "attempt_state"),
    [
        (
            ExchangeRejected("no", "E9", "do-not-store"),
            ResultCode.REFUSED_RECORDED,
            LegStatus.REJECTED,
            AttemptState.REJECTED,
        ),
        (
            InsufficientMargin("no"),
            ResultCode.REFUSED_RECORDED,
            LegStatus.REJECTED,
            AttemptState.REJECTED,
        ),
        (
            AuthFailed("no"),
            ResultCode.REFUSED_RECORDED,
            LegStatus.REJECTED,
            AttemptState.REJECTED,
        ),
        (
            NotSupported("place_order"),
            ResultCode.NOT_SENT_RECORDED,
            LegStatus.FAILED_NOT_SENT,
            AttemptState.NOT_SENT,
        ),
        (
            ValidationFailed("no"),
            ResultCode.NOT_SENT_RECORDED,
            LegStatus.FAILED_NOT_SENT,
            AttemptState.NOT_SENT,
        ),
        (
            ExchangeDown("no"),
            ResultCode.NOT_SENT_RECORDED,
            LegStatus.FAILED_NOT_SENT,
            AttemptState.NOT_SENT,
        ),
        (
            RateLimited("no"),
            ResultCode.UNCLEAR_RECORDED,
            LegStatus.UNCLEAR,
            AttemptState.UNCLEAR,
        ),
        (
            UnknownOutcome("no"),
            ResultCode.UNCLEAR_RECORDED,
            LegStatus.UNCLEAR,
            AttemptState.UNCLEAR,
        ),
        (
            UnknownOutcome("no", conclusive_after_ms=50_000),
            ResultCode.UNCLEAR_RECORDED,
            LegStatus.UNCLEAR,
            AttemptState.UNCLEAR,
        ),
        (
            RuntimeError("boom"),
            ResultCode.UNCLEAR_RECORDED,
            LegStatus.UNCLEAR,
            AttemptState.UNCLEAR,
        ),
    ],
)
async def test_place_order_error_mapping(
    engine_store, error, result, leg_status, attempt_state
) -> None:
    adapter = ScriptedAdapter(error=error)
    repo, adapter, executor = await _ready(engine_store, adapter)
    report = await executor.execute_action(USER, REQUEST, {LEG: plan_intent()})
    item = report.legs[0]
    assert item.result is result
    assert item.leg.status is leg_status
    assert item.leg.attempts[-1].state is attempt_state
    assert len(adapter.calls) == 1
    reason = item.leg.attempts[-1].reason
    if reason is not None:
        assert "do-not-store" not in reason
        assert type(error).__name__ in reason
    if isinstance(error, UnknownOutcome) and error.conclusive_after_ms is not None:
        assert item.leg.attempts[-1].conclusive_after_ms == 50_000
    await _assert_folded(repo, item.leg)


async def test_outer_timeout_is_unclear(engine_store) -> None:
    gate = __import__("asyncio").Event()
    adapter = ScriptedAdapter(gate=gate)
    repo, adapter, executor = await _ready(engine_store, adapter)
    executor._config = executor._config.__class__(send_timeout_s=0.01)
    report = await executor.execute_action(USER, REQUEST, {LEG: plan_intent()})
    item = report.legs[0]
    assert item.result is ResultCode.UNCLEAR_RECORDED
    assert item.leg.status is LegStatus.UNCLEAR
    assert len(adapter.calls) == 1
    gate.set()
    await _assert_folded(repo, item.leg)


@pytest.mark.parametrize("plan_id", ["planid", "wrongidwrongidwrongidwrongid12", "derived"])
async def test_send_always_uses_derived_client_order_id(engine_store, plan_id) -> None:
    adapter = ScriptedAdapter()
    repo, adapter, executor = await _ready(engine_store, adapter)
    derived = derive_client_order_id(REQUEST, LEG, 1)
    intent_id = derived if plan_id == "derived" else plan_id
    await executor.execute_action(USER, REQUEST, {LEG: plan_intent(client_order_id=intent_id)})
    assert len(adapter.calls) == 1
    assert adapter.calls[0].client_order_id == derived
    stored = await repo.get_leg(USER, LEG)
    assert stored.attempts[-1].client_order_id == derived


async def test_write_ahead_is_visible_when_adapter_is_called(engine_store) -> None:
    repo = engine_store.repo
    await store_action(repo, REQUEST, (pending_exec_leg(request_id=REQUEST, leg_id=LEG),))
    seen: dict[str, object] = {}

    async def observe(intent) -> None:
        stored = await repo.get_leg(USER, LEG)
        seen["status"] = stored.status
        seen["client"] = stored.attempts[-1].client_order_id
        seen["intent"] = intent.client_order_id

    adapter = ScriptedAdapter(on_place=observe)
    executor = make_executor(repo, FakeProvider(default=adapter))
    await executor.execute_action(USER, REQUEST, {LEG: plan_intent()})
    derived = derive_client_order_id(REQUEST, LEG, 1)
    assert seen["status"] is LegStatus.SENDING
    assert seen["client"] == derived
    assert seen["intent"] == derived


async def test_execute_stored_action_sends_once_with_derived_id(engine_store) -> None:
    repo = engine_store.repo
    legs = (
        pending_exec_leg(request_id=REQUEST, leg_id=LEG),
        pending_exec_leg(request_id=REQUEST, leg_id=LEG2, account_ref="acct-2"),
    )
    await store_action(repo, REQUEST, legs)
    adapters = {"acct-1": ScriptedAdapter(), "acct-2": ScriptedAdapter()}
    executor = make_executor(repo, FakeProvider(adapters=adapters))
    report = await executor.execute_stored_action(USER, REQUEST)
    assert len(adapters["acct-1"].calls) == 1
    assert len(adapters["acct-2"].calls) == 1
    first_id = derive_client_order_id(REQUEST, LEG, 1)
    second_id = derive_client_order_id(REQUEST, LEG2, 1)
    assert adapters["acct-1"].calls[0].client_order_id == first_id
    assert adapters["acct-2"].calls[0].client_order_id == second_id
    assert adapters["acct-1"].calls[0].client_order_id != "placeholder"
    assert adapters["acct-2"].calls[0].client_order_id != "placeholder"
    assert {item.result for item in report.legs} == {ResultCode.SENT_RECORDED}


async def test_rejected_reason_omits_exchange_text(engine_store) -> None:
    adapter = ScriptedAdapter(error=ExchangeRejected("no", "E9", "raw-exchange-text"))
    repo, adapter, executor = await _ready(engine_store, adapter)
    report = await executor.execute_action(USER, REQUEST, {LEG: plan_intent()})
    reason = report.legs[0].leg.attempts[-1].reason
    assert reason == "ExchangeRejected E9"
    events = await repo.list_events(USER, LEG)
    blob = str([row.payload for row in events])
    assert "raw-exchange-text" not in blob
