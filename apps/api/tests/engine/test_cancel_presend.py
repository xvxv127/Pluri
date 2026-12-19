"""Cancel pre-send checkers and OperationNotApplied storage. SIMULATED. No sends."""

from decimal import Decimal

import pytest
from pydantic import SecretStr
from tests.engine.executor_support import NOW, USER, fake_instrument, pending_exec_leg, store_action
from tests.engine.helpers import pending_leg

from pluri_api.domain.enums import (
    ExchangeEnvironment,
    OrderSide,
    OrderStatus,
    OrderType,
    RequestType,
    TimeInForce,
)
from pluri_api.domain.errors import RateLimited
from pluri_api.domain.models import ExchangeOrder
from pluri_api.engine.enums import LegStatus
from pluri_api.engine.models import AdapterUnclear, AttemptStarted, OperationNotApplied
from pluri_api.engine.presend import (
    ALREADY_FINAL,
    CHECK_FAILED,
    NO_OPEN_ORDERS,
    TARGET_NOT_FOUND,
    CancelAllPreSendChecker,
    CancelPreSendChecker,
)
from pluri_api.engine.specs import CancelAllSpec, CancelSpec
from pluri_api.exchanges.session import AdapterSession

REQUEST = pending_leg().request_id
LEG = pending_leg().leg_id
TARGET = "target1"


def _session() -> AdapterSession:
    return AdapterSession(
        account_ref="acct-1",
        exchange_code="fake",
        environment=ExchangeEnvironment.TESTNET,
        secrets={"api_key": SecretStr("test-only-secret")},
    )


def _leg():
    return pending_exec_leg(request_id=REQUEST, leg_id=LEG)


def _cancel_spec() -> CancelSpec:
    return CancelSpec(instrument=fake_instrument(), target_order_ref=TARGET)


def _cancel_all_spec(*, instrument: bool = True) -> CancelAllSpec:
    return CancelAllSpec(
        exchange_code="fake",
        instrument=fake_instrument() if instrument else None,
    )


def _order(status: OrderStatus, *, symbol: str = "FAKE-AAA") -> ExchangeOrder:
    filled = Decimal("0")
    if status is OrderStatus.PARTIALLY_FILLED:
        filled = Decimal("0.4")
    if status is OrderStatus.FILLED:
        filled = Decimal("1")
    return ExchangeOrder.model_validate(
        {
            "exchange_order_id": "oid-1",
            "client_order_id": TARGET,
            "instrument_symbol": symbol,
            "order_side": OrderSide.BUY,
            "order_type": OrderType.LIMIT,
            "reduce_only": False,
            "limit_price": "12.5",
            "time_in_force": TimeInForce.GTC,
            "status": status,
            "quantity": "1",
            "filled_quantity": filled,
            "raw_status": status.value,
        }
    )


class RecordingLookup:
    """TEST ONLY. Records lookup and raises on any other call."""

    def __init__(
        self,
        result: ExchangeOrder | None = None,
        error: BaseException | None = None,
    ):
        self.result = result
        self.error = error
        self.calls: list[str] = []

    async def get_order_by_client_id(self, session, instrument, client_order_id):
        del session, instrument
        self.calls.append(client_order_id)
        if self.error is not None:
            raise self.error
        return self.result

    def __getattr__(self, name: str):
        raise AssertionError(f"unexpected adapter call {name}")


class RecordingOpenOrders:
    """TEST ONLY. Records get_open_orders and raises on any other call."""

    def __init__(
        self,
        orders: list[ExchangeOrder] | None = None,
        error: BaseException | None = None,
    ):
        self.orders = orders if orders is not None else []
        self.error = error
        self.calls = 0

    async def get_open_orders(self, session):
        del session
        self.calls += 1
        if self.error is not None:
            raise self.error
        return list(self.orders)

    def __getattr__(self, name: str):
        raise AssertionError(f"unexpected adapter call {name}")


@pytest.mark.parametrize("status", [OrderStatus.OPEN, OrderStatus.PARTIALLY_FILLED])
async def test_open_target_passes(status: OrderStatus) -> None:
    reader = RecordingLookup(result=_order(status))
    result = await CancelPreSendChecker().check(_leg(), _cancel_spec(), _session(), reader)
    assert result.ok is True
    assert reader.calls == [TARGET]


@pytest.mark.parametrize(
    "status",
    [OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.REJECTED, OrderStatus.EXPIRED],
)
async def test_final_target_is_already_final(status: OrderStatus) -> None:
    reader = RecordingLookup(result=_order(status))
    result = await CancelPreSendChecker().check(_leg(), _cancel_spec(), _session(), reader)
    assert result.ok is False
    assert result.reason_code == ALREADY_FINAL


async def test_missing_target_is_target_not_found() -> None:
    reader = RecordingLookup(result=None)
    result = await CancelPreSendChecker().check(_leg(), _cancel_spec(), _session(), reader)
    assert result.ok is False
    assert result.reason_code == TARGET_NOT_FOUND


@pytest.mark.parametrize("error", [RateLimited("slow"), TimeoutError("late"), RuntimeError("x")])
async def test_cancel_failed_lookup_is_never_ok(error: BaseException) -> None:
    reader = RecordingLookup(error=error)
    result = await CancelPreSendChecker().check(_leg(), _cancel_spec(), _session(), reader)
    assert result.ok is False
    assert result.reason_code == CHECK_FAILED


async def test_cancel_checker_calls_lookup_only() -> None:
    reader = RecordingLookup(result=_order(OrderStatus.OPEN))
    result = await CancelPreSendChecker().check(_leg(), _cancel_spec(), _session(), reader)
    assert result.ok is True
    assert reader.calls == [TARGET]


async def test_scoped_open_orders_pass() -> None:
    reader = RecordingOpenOrders(orders=[_order(OrderStatus.OPEN)])
    result = await CancelAllPreSendChecker().check(
        _leg(), _cancel_all_spec(), _session(), reader
    )
    assert result.ok is True
    assert reader.calls == 1


async def test_empty_book_is_no_open_orders() -> None:
    reader = RecordingOpenOrders(orders=[])
    result = await CancelAllPreSendChecker().check(
        _leg(), _cancel_all_spec(instrument=False), _session(), reader
    )
    assert result.ok is False
    assert result.reason_code == NO_OPEN_ORDERS


async def test_other_market_is_no_open_orders_for_this_scope() -> None:
    reader = RecordingOpenOrders(orders=[_order(OrderStatus.OPEN, symbol="FAKE-BBB")])
    result = await CancelAllPreSendChecker().check(
        _leg(), _cancel_all_spec(), _session(), reader
    )
    assert result.ok is False
    assert result.reason_code == NO_OPEN_ORDERS


@pytest.mark.parametrize("error", [RateLimited("slow"), TimeoutError("late"), RuntimeError("x")])
async def test_cancel_all_failed_read_is_never_ok(error: BaseException) -> None:
    reader = RecordingOpenOrders(error=error)
    result = await CancelAllPreSendChecker().check(
        _leg(), _cancel_all_spec(), _session(), reader
    )
    assert result.ok is False
    assert result.reason_code == CHECK_FAILED


async def test_cancel_all_checker_calls_get_open_orders_only() -> None:
    reader = RecordingOpenOrders(orders=[_order(OrderStatus.OPEN)])
    result = await CancelAllPreSendChecker().check(
        _leg(), _cancel_all_spec(instrument=False), _session(), reader
    )
    assert result.ok is True
    assert reader.calls == 1


async def test_early_operation_not_applied_stores_nothing(engine_store) -> None:
    repo = engine_store.repo
    request_id = REQUEST
    leg_id = LEG
    await store_action(
        repo,
        request_id,
        (pending_exec_leg(request_id=request_id, leg_id=leg_id),),
        kind=RequestType.CANCEL,
    )
    await repo.apply_event(
        leg_id,
        AttemptStarted(
            sequence=1,
            attempt_no=1,
            not_before_lookup_ms=NOW + 1_000,
            claim_id="claim1",
        ),
        NOW,
    )
    await repo.apply_event(
        leg_id,
        AdapterUnclear(sequence=2, attempt_no=1, conclusive_after_ms=NOW + 2_000),
        NOW,
    )
    before = await repo.get_leg(USER, leg_id)
    early = await repo.apply_event(
        leg_id,
        OperationNotApplied(sequence=3, attempt_no=1, now_ms=NOW + 1_999),
        NOW,
    )
    assert early == before
    assert early.status is LegStatus.UNCLEAR
    events = await repo.list_events(USER, leg_id)
    assert [row.event_type for row in events] == ["AttemptStarted", "AdapterUnclear"]
    ready = await repo.apply_event(
        leg_id,
        OperationNotApplied(sequence=3, attempt_no=1, now_ms=NOW + 2_000),
        NOW,
    )
    assert ready.status is LegStatus.NOT_PLACED
    stored = await repo.list_events(USER, leg_id)
    assert [row.event_type for row in stored] == [
        "AttemptStarted",
        "AdapterUnclear",
        "OperationNotApplied",
    ]
