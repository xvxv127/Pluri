"""OPEN send path uses the G1 guard before the claim. SIMULATED fakes only."""

from __future__ import annotations

import asyncio
import logging
from decimal import Decimal
from uuid import UUID

import pytest
from pydantic import SecretStr
from tests.engine.executor_support import (
    FINGERPRINT,
    NOW,
    USER,
    FakeClock,
    FakeProvider,
    FakeSleeper,
    ScriptedAdapter,
    fake_instrument,
    make_executor,
    pending_exec_leg,
    store_action,
)
from tests.engine.recovery_support import LEG, REQUEST
from tests.engine.test_resend import ResendAdapter
from tests.pause_support import AllowAllGate, DenyAllGate

from pluri_api.domain.enums import (
    ExchangeEnvironment,
    MarginMode,
    OrderSide,
    OrderType,
    PositionSide,
    RequestType,
    TimeInForce,
)
from pluri_api.domain.errors import ExchangeRejected
from pluri_api.domain.ids import derive_client_order_id
from pluri_api.domain.models import OrderIntent, Position
from pluri_api.engine.enums import ActionStatus, LegStatus
from pluri_api.engine.executor import ResultCode
from pluri_api.engine.guardrails import (
    ACCOUNT_EXPOSURE_TOO_LARGE,
    LIMIT_PRICE_TOO_FAR,
    ORDER_TOO_LARGE,
    PRICE_SOURCES_DISAGREE,
    PRICE_STALE,
    PRICE_UNAVAILABLE,
    SLIPPAGE_TOO_WIDE,
    GuardrailPreflightChecker,
    GuardrailPreSendChecker,
    ReferencePrices,
)
from pluri_api.engine.models import Action, AdapterRejected, AttemptStarted
from pluri_api.engine.presend import CHECK_FAILED, PreSendResult
from pluri_api.engine.resend import ResendCode, ResendConfig, ResendService
from pluri_api.engine.serialization import event_from_payload
from pluri_api.engine.specs import CancelSpec, OrderSpec
from pluri_api.exchanges.session import AdapterSession

LEG2 = UUID("cccccccc-cccc-cccc-cccc-cccccccccccc")
LEG3 = UUID("dddddddd-dddd-dddd-dddd-dddddddddddd")
REQUEST2 = UUID("ffffffff-ffff-ffff-ffff-ffffffffffff")
_NOW = 1_000.0
_ORACLE = Decimal("17.25")
_MID = Decimal("17.25")
_LIMIT = Decimal("17.25")
_QTY = Decimal("3.5")
_TOO_LARGE_QTY = Decimal("600")


class _Clock:
    def __init__(self, now: float = _NOW) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class _Prices:
    def __init__(self, prices: ReferencePrices | None = None) -> None:
        self.prices = prices or ReferencePrices(_ORACLE, _MID, _NOW)

    async def prices_for(self, instrument: object) -> ReferencePrices:
        del instrument
        return self.prices


class _Positions:
    def __init__(self, items: list[Position] | None = None) -> None:
        self.items = items or []

    async def get_positions(self, session: AdapterSession) -> list[Position]:
        del session
        return list(self.items)


class _OpenOrders:
    async def get_open_orders(self, session: AdapterSession):
        del session
        return []


class _Instruments:
    async def list_instruments(self, session: AdapterSession):
        del session
        return [fake_instrument()]


class _Inflight:
    async def list_inflight_open_legs(self, exchange_code: str, account_ref: str):
        del exchange_code, account_ref
        return []


class RecordingOpenChecker:
    """TEST ONLY. Records the spec and returns a scripted pre-send result."""

    def __init__(
        self,
        *,
        ok: bool = True,
        reason_code: str = "",
        error: BaseException | None = None,
        hang_s: float | None = None,
    ) -> None:
        self.ok = ok
        self.reason_code = reason_code
        self.error = error
        self.hang_s = hang_s
        self.specs: list[object] = []
        self.calls = 0

    async def check(
        self,
        leg: object,
        spec: object,
        session: object,
        adapter: object,
    ) -> PreSendResult:
        del leg, session, adapter
        self.calls += 1
        self.specs.append(spec)
        if self.hang_s is not None:
            await asyncio.sleep(self.hang_s)
        if self.error is not None:
            raise self.error
        return PreSendResult(ok=self.ok, reason_code=self.reason_code)


def _session() -> AdapterSession:
    return AdapterSession(
        account_ref="acct-1",
        exchange_code="fake",
        environment=ExchangeEnvironment.TESTNET,
        secrets={"api_key": SecretStr("test-only-secret")},
    )


def _intent(
    *,
    quantity: Decimal = _QTY,
    limit_price: Decimal | None = _LIMIT,
    order_type: OrderType = OrderType.LIMIT,
    reduce_only: bool = False,
    max_slippage_bps: int | None = None,
    side: OrderSide = OrderSide.BUY,
) -> OrderIntent:
    payload: dict[str, object] = {
        "client_order_id": "planid",
        "instrument": fake_instrument(),
        "order_side": side,
        "order_type": order_type,
        "quantity": quantity,
        "limit_price": limit_price,
        "time_in_force": (
            TimeInForce.GTC if order_type is OrderType.LIMIT else TimeInForce.IOC
        ),
        "reduce_only": reduce_only,
    }
    if max_slippage_bps is not None:
        payload["max_slippage_bps"] = max_slippage_bps
    return OrderIntent.model_validate(payload)


def _position(size: Decimal) -> Position:
    return Position.model_validate(
        {
            "instrument": fake_instrument(),
            "side": PositionSide.LONG,
            "size": size,
            "entry_price": _ORACLE,
            "mark_price": _ORACLE,
            "leverage": 5,
            "margin_mode": MarginMode.CROSS,
            "unrealized_pnl": "0",
        }
    )


def _guard(
    prices: _Prices | None = None,
    positions: _Positions | None = None,
    clock: _Clock | None = None,
) -> GuardrailPreSendChecker:
    return GuardrailPreSendChecker(
        GuardrailPreflightChecker(
            prices or _Prices(),
            positions or _Positions(),
            clock=clock or _Clock(),
            open_orders=_OpenOrders(),
            instruments=_Instruments(),
            inflight=_Inflight(),
        )
    )


def _started_count(events: list[object]) -> int:
    return sum(1 for row in events if getattr(row, "event_type", None) == "AttemptStarted")


async def _store_open(repo, quantity: Decimal = _QTY, leg_id: UUID = LEG) -> None:
    await store_action(
        repo,
        REQUEST,
        (pending_exec_leg(request_id=REQUEST, leg_id=leg_id, quantity=quantity),),
    )


async def test_order_within_limits_is_sent_once(engine_store) -> None:
    repo = engine_store.repo
    await _store_open(repo)
    adapter = ScriptedAdapter()
    executor = make_executor(
        repo, FakeProvider(default=adapter), open_checker=_guard()
    )
    report = await executor.send_leg(USER, LEG, {LEG: _intent()})
    assert report.result is ResultCode.SENT_RECORDED
    assert len(adapter.calls) == 1


@pytest.mark.parametrize(
    ("reason", "intent", "prices", "positions", "clock"),
    [
        (
            ORDER_TOO_LARGE,
            _intent(quantity=_TOO_LARGE_QTY),
            _Prices(),
            _Positions(),
            _Clock(),
        ),
        (
            ACCOUNT_EXPOSURE_TOO_LARGE,
            _intent(quantity=Decimal("99.1")),
            _Prices(ReferencePrices(Decimal("100"), Decimal("100"), _NOW)),
            _Positions([_position(Decimal("401"))]),
            _Clock(),
        ),
        (
            LIMIT_PRICE_TOO_FAR,
            _intent(limit_price=Decimal("18.20")),
            _Prices(),
            _Positions(),
            _Clock(),
        ),
        (
            SLIPPAGE_TOO_WIDE,
            _intent(
                order_type=OrderType.MARKET,
                limit_price=None,
                max_slippage_bps=501,
            ),
            _Prices(),
            _Positions(),
            _Clock(),
        ),
        (
            PRICE_STALE,
            _intent(),
            _Prices(),
            _Positions(),
            _Clock(_NOW + 15.0001),
        ),
        (
            PRICE_SOURCES_DISAGREE,
            _intent(),
            _Prices(ReferencePrices(_ORACLE, Decimal("17.50"), _NOW)),
            _Positions(),
            _Clock(),
        ),
        (
            PRICE_UNAVAILABLE,
            _intent(),
            _Prices(ReferencePrices(None, _MID, _NOW)),
            _Positions(),
            _Clock(),
        ),
    ],
)
async def test_guard_refusal_is_presend_refused_and_not_sent(
    engine_store,
    reason: str,
    intent: OrderIntent,
    prices: _Prices,
    positions: _Positions,
    clock: _Clock,
) -> None:
    repo = engine_store.repo
    await _store_open(repo, quantity=intent.quantity)
    adapter = ScriptedAdapter()
    executor = make_executor(
        repo,
        FakeProvider(default=adapter),
        open_checker=_guard(prices, positions, clock),
    )
    report = await executor.send_leg(USER, LEG, {LEG: intent})
    assert report.result is ResultCode.PRESEND_REFUSED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.SKIPPED_INVALID
    assert stored.attempts == ()
    events = await repo.list_events(USER, LEG)
    assert _started_count(events) == 0
    failed = event_from_payload(events[0].payload)
    assert failed.reason == reason
    assert adapter.calls == []


@pytest.mark.parametrize(
    "checker",
    [
        RecordingOpenChecker(error=RuntimeError("guard")),
        RecordingOpenChecker(hang_s=0.05),
        RecordingOpenChecker(ok=False, reason_code=CHECK_FAILED),
    ],
)
async def test_guard_failure_is_check_unavailable(
    engine_store, checker: RecordingOpenChecker
) -> None:
    repo = engine_store.repo
    await _store_open(repo)
    adapter = ScriptedAdapter()
    used = checker
    if checker.hang_s is not None:
        used = GuardrailPreSendChecker(_HangPreflight(), read_timeout_s=0.01)  # type: ignore[arg-type]
    executor = make_executor(
        repo, FakeProvider(default=adapter), open_checker=used
    )
    report = await executor.send_leg(USER, LEG, {LEG: _intent()})
    assert report.result is ResultCode.CHECK_UNAVAILABLE
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.PENDING
    assert await repo.list_events(USER, LEG) == []
    assert adapter.calls == []


class _HangPreflight:
    async def check(self, spec: OrderSpec, session: AdapterSession) -> object:
        del spec, session
        await asyncio.sleep(1)
        raise AssertionError("timeout should have fired")


async def test_reduce_only_open_intent_is_mismatch(engine_store) -> None:
    repo = engine_store.repo
    await _store_open(repo)
    adapter = ScriptedAdapter()
    checker = RecordingOpenChecker()
    executor = make_executor(
        repo, FakeProvider(default=adapter), open_checker=checker
    )
    report = await executor.send_leg(USER, LEG, {LEG: _intent(reduce_only=True)})
    assert report.result is ResultCode.INTENT_MISMATCH
    assert checker.calls == 0
    assert adapter.calls == []
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.PENDING


async def test_guard_sees_the_intent_that_will_be_sent(engine_store) -> None:
    repo = engine_store.repo
    await _store_open(repo)
    adapter = ScriptedAdapter()
    checker = RecordingOpenChecker()
    intent = _intent(quantity=_QTY, limit_price=_LIMIT, side=OrderSide.SELL)
    executor = make_executor(
        repo, FakeProvider(default=adapter), open_checker=checker
    )
    report = await executor.send_leg(USER, LEG, {LEG: intent})
    assert report.result is ResultCode.SENT_RECORDED
    seen = checker.specs[0]
    assert isinstance(seen, OrderSpec)
    assert seen.quantity == intent.quantity
    assert seen.order_side == intent.order_side
    assert seen.limit_price == intent.limit_price
    assert adapter.calls[0].quantity == intent.quantity
    assert adapter.calls[0].order_side == intent.order_side
    assert adapter.calls[0].limit_price == intent.limit_price


async def test_paused_system_never_calls_the_guard(engine_store) -> None:
    repo = engine_store.repo
    await _store_open(repo)
    adapter = ScriptedAdapter()
    checker = RecordingOpenChecker()
    executor = make_executor(
        repo,
        FakeProvider(default=adapter),
        open_checker=checker,
        pause_gate=DenyAllGate(),
    )
    report = await executor.send_leg(USER, LEG, {LEG: _intent()})
    assert report.result is ResultCode.PAUSED
    assert checker.calls == 0
    assert adapter.calls == []


async def test_two_legs_one_refused_one_sent(engine_store) -> None:
    repo = engine_store.repo
    await store_action(
        repo,
        REQUEST,
        (
            pending_exec_leg(request_id=REQUEST, leg_id=LEG, quantity=_QTY),
            pending_exec_leg(request_id=REQUEST, leg_id=LEG2, quantity=_TOO_LARGE_QTY),
        ),
    )
    adapter = ScriptedAdapter()
    executor = make_executor(
        repo, FakeProvider(default=adapter), open_checker=_guard()
    )
    report = await executor.execute_action(
        USER,
        REQUEST,
        {LEG: _intent(), LEG2: _intent(quantity=_TOO_LARGE_QTY)},
    )
    by_id = {item.leg.leg_id: item for item in report.legs}
    assert by_id[LEG].result is ResultCode.SENT_RECORDED
    assert by_id[LEG2].result is ResultCode.PRESEND_REFUSED
    assert len(adapter.calls) == 1
    assert (await repo.get_leg(USER, LEG2)).status is LegStatus.SKIPPED_INVALID
    assert report.action_status is ActionStatus.COMPLETED_WITH_FAILURES


async def test_wrapper_non_order_spec_is_check_failed() -> None:
    checker = GuardrailPreSendChecker(
        GuardrailPreflightChecker(
            _Prices(),
            _Positions(),
            clock=_Clock(),
            open_orders=_OpenOrders(),
            instruments=_Instruments(),
            inflight=_Inflight(),
        )
    )
    spec = CancelSpec(instrument=fake_instrument(), target_order_ref="target1")
    result = await checker.check(object(), spec, _session(), object())  # type: ignore[arg-type]
    assert result.ok is False
    assert result.reason_code == CHECK_FAILED


async def test_wrapper_timeout_is_check_failed() -> None:
    checker = GuardrailPreSendChecker(_HangPreflight(), read_timeout_s=0.01)  # type: ignore[arg-type]
    result = await checker.check(
        object(),  # type: ignore[arg-type]
        OrderSpec.from_intent(_intent()),
        _session(),
        object(),
    )
    assert result.ok is False
    assert result.reason_code == CHECK_FAILED


async def test_wrapper_exception_is_check_failed() -> None:
    class Boom:
        async def check(self, spec: OrderSpec, session: AdapterSession) -> object:
            del spec, session
            raise RuntimeError("guard")

    checker = GuardrailPreSendChecker(Boom())  # type: ignore[arg-type]
    result = await checker.check(
        object(),  # type: ignore[arg-type]
        OrderSpec.from_intent(_intent()),
        _session(),
        object(),
    )
    assert result.ok is False
    assert result.reason_code == CHECK_FAILED


async def test_wrapper_cancelled_error_propagates() -> None:
    class Cancel:
        async def check(self, spec: OrderSpec, session: AdapterSession) -> object:
            del spec, session
            raise asyncio.CancelledError

    checker = GuardrailPreSendChecker(Cancel())  # type: ignore[arg-type]
    with pytest.raises(asyncio.CancelledError):
        await checker.check(
            object(),  # type: ignore[arg-type]
            OrderSpec.from_intent(_intent()),
            _session(),
            object(),
        )


async def test_wrapper_maps_ok_and_refusal_codes() -> None:
    ok = GuardrailPreSendChecker(
        GuardrailPreflightChecker(
            _Prices(),
            _Positions(),
            clock=_Clock(),
            open_orders=_OpenOrders(),
            instruments=_Instruments(),
            inflight=_Inflight(),
        )
    )
    passed = await ok.check(
        object(),  # type: ignore[arg-type]
        OrderSpec.from_intent(_intent()),
        _session(),
        object(),
    )
    refused = await ok.check(
        object(),  # type: ignore[arg-type]
        OrderSpec.from_intent(_intent(quantity=_TOO_LARGE_QTY)),
        _session(),
        object(),
    )
    assert passed.ok is True
    assert passed.reason_code == ""
    assert refused.ok is False
    assert refused.reason_code == ORDER_TOO_LARGE


async def _seed_rejected_with_spec(
    repo,
    spec: OrderSpec,
    quantity: Decimal,
    *,
    request_id: UUID = REQUEST,
    leg_id: UUID = LEG,
) -> ResendAdapter:
    await repo.create_action(
        USER,
        Action(
            request_id=request_id,
            legs=(pending_exec_leg(request_id=request_id, leg_id=leg_id, quantity=quantity),),
        ),
        RequestType.OPEN,
        FINGERPRINT,
        NOW,
        {leg_id: spec},
    )
    await repo.apply_event(
        leg_id,
        AttemptStarted(
            sequence=1,
            attempt_no=1,
            not_before_lookup_ms=NOW + 1_000,
            claim_id="claimg",
        ),
        NOW,
    )
    await repo.apply_event(
        leg_id,
        AdapterRejected(sequence=2, attempt_no=1, reason="ExchangeRejected"),
        NOW,
    )
    adapter = ResendAdapter(ScriptedAdapter(error=ExchangeRejected("no", "E1", "hidden")))
    adapter.placer.calls.clear()
    return adapter


def _resend(repo, adapter: ResendAdapter, preflight: GuardrailPreflightChecker) -> ResendService:
    provider = FakeProvider(default=adapter)
    clock = FakeClock(NOW)
    sleeper = FakeSleeper()
    return ResendService(
        repo,
        make_executor(repo, provider, clock=clock, sleeper=sleeper),
        provider,
        preflight,
        clock,
        sleeper,
        ResendConfig(),
        pause_gate=AllowAllGate(),
    )


async def test_resend_guardrail_refuses_too_large_and_allows_reduce_only(
    engine_store,
) -> None:
    repo = engine_store.repo
    too_large = OrderSpec.from_intent(_intent(quantity=_TOO_LARGE_QTY))
    adapter = await _seed_rejected_with_spec(repo, too_large, _TOO_LARGE_QTY)
    preflight = GuardrailPreflightChecker(
        _Prices(),
        _Positions(),
        clock=_Clock(),
        open_orders=_OpenOrders(),
        instruments=_Instruments(),
        inflight=_Inflight(),
    )
    result = await _resend(repo, adapter, preflight).resend(USER, LEG)
    assert result.code is ResendCode.PREFLIGHT_REFUSED
    assert result.reason_code == ORDER_TOO_LARGE
    assert adapter.calls == []

    reduce_spec = OrderSpec.from_intent(_intent(reduce_only=True))
    adapter2 = await _seed_rejected_with_spec(
        repo, reduce_spec, _QTY, request_id=REQUEST2, leg_id=LEG3
    )
    prices = _Prices()
    positions = _Positions()
    reduce_preflight = GuardrailPreflightChecker(
        prices,
        positions,
        clock=_Clock(),
        open_orders=_OpenOrders(),
        instruments=_Instruments(),
        inflight=_Inflight(),
    )
    reduce_result = await _resend(repo, adapter2, reduce_preflight).resend(USER, LEG3)
    assert reduce_result.code is not ResendCode.PREFLIGHT_REFUSED
    assert adapter2.calls == []


async def test_open_guard_logs_omit_prices_sizes_and_ids(engine_store, caplog) -> None:
    repo = engine_store.repo
    await _store_open(repo, quantity=_TOO_LARGE_QTY)
    adapter = ScriptedAdapter()
    executor = make_executor(
        repo, FakeProvider(default=adapter), open_checker=_guard()
    )
    derived = derive_client_order_id(REQUEST, LEG, 1)
    with caplog.at_level(logging.INFO):
        await executor.send_leg(USER, LEG, {LEG: _intent(quantity=_TOO_LARGE_QTY)})
    text = caplog.text
    assert derived not in text
    assert "oid-1" not in text
    assert USER not in text
    assert "17.25" not in text
    assert "600" not in text
    assert str(REQUEST) not in text
