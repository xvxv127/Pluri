"""Close pre-send checker. Fake adapter only. SIMULATED. No store."""

from decimal import Decimal

import pytest
from pydantic import SecretStr
from tests.engine.executor_support import fake_instrument, pending_exec_leg
from tests.engine.helpers import pending_leg
from tests.engine.recovery_support import fake_exchange

from pluri_api.domain.enums import (
    ExchangeEnvironment,
    MarginMode,
    OrderSide,
    OrderType,
    PositionSide,
    TimeInForce,
)
from pluri_api.domain.errors import RateLimited
from pluri_api.domain.models import OrderIntent, Position
from pluri_api.engine.close_plan import NO_POSITION, build_close_spec
from pluri_api.engine.presend import (
    CHECK_FAILED,
    POSITION_SMALLER,
    SIDE_CHANGED,
    ClosePreSendChecker,
)
from pluri_api.exchanges.session import AdapterSession

REQUEST = pending_leg().request_id
LEG = pending_leg().leg_id


def _session() -> AdapterSession:
    return AdapterSession(
        account_ref="acct-1",
        exchange_code="fake",
        environment=ExchangeEnvironment.TESTNET,
        secrets={"api_key": SecretStr("test-only-secret")},
    )


def _leg():
    return pending_exec_leg(request_id=REQUEST, leg_id=LEG, quantity=Decimal("1"))


def _spec_from_live(position: Position, quantity: str | None = None):
    spec = build_close_spec(position, 20)
    if quantity is None:
        return spec
    return spec.model_copy(update={"quantity": Decimal(quantity)})


async def _open_long(adapter, size: str = "1") -> Position:
    adapter.set_price("FAKE-AAA", Decimal("100"), Decimal("0"))
    session = _session()
    await adapter.place_order(
        session,
        OrderIntent.model_validate(
            {
                "client_order_id": "openlong1",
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
    positions = await adapter.get_positions(session)
    return positions[0]


class RecordingReader:
    """TEST ONLY. Records get_positions and raises on any other call."""

    def __init__(self, inner) -> None:
        self.inner = inner
        self.calls: list[str] = []

    async def get_positions(self, session: AdapterSession):
        self.calls.append("get_positions")
        return await self.inner.get_positions(session)

    def __getattr__(self, name: str):
        raise AssertionError(f"unexpected adapter call {name}")


class FailingReader:
    def __init__(self, error: BaseException) -> None:
        self.error = error
        self.calls = 0

    async def get_positions(self, session: AdapterSession):
        del session
        self.calls += 1
        raise self.error


async def test_matching_live_position_passes() -> None:
    adapter = fake_exchange()
    live = await _open_long(adapter, "1")
    result = await ClosePreSendChecker().check(
        _leg(), _spec_from_live(live), _session(), adapter
    )
    assert result.ok is True


async def test_flat_account_is_no_position() -> None:
    adapter = fake_exchange()
    spec = build_close_spec(
        Position.model_validate(
            {
                "instrument": fake_instrument(),
                "side": PositionSide.LONG,
                "size": "1",
                "entry_price": "100",
                "mark_price": "100",
                "leverage": 5,
                "margin_mode": MarginMode.CROSS,
                "unrealized_pnl": "0",
            }
        ),
        20,
    )
    result = await ClosePreSendChecker().check(_leg(), spec, _session(), adapter)
    assert result.ok is False
    assert result.reason_code == NO_POSITION


async def test_side_changed_is_refused() -> None:
    adapter = fake_exchange()
    live = await _open_long(adapter, "1")
    spec = _spec_from_live(live).model_copy(
        update={"position_side": PositionSide.SHORT, "order_side": OrderSide.BUY}
    )
    result = await ClosePreSendChecker().check(_leg(), spec, _session(), adapter)
    assert result.ok is False
    assert result.reason_code == SIDE_CHANGED


async def test_smaller_live_position_is_refused() -> None:
    adapter = fake_exchange()
    live = await _open_long(adapter, "1")
    spec = _spec_from_live(live, quantity="2")
    result = await ClosePreSendChecker().check(
        pending_exec_leg(request_id=REQUEST, leg_id=LEG, quantity=Decimal("2")),
        spec,
        _session(),
        adapter,
    )
    assert result.ok is False
    assert result.reason_code == POSITION_SMALLER


async def test_bigger_live_position_is_allowed() -> None:
    adapter = fake_exchange()
    live = await _open_long(adapter, "2")
    spec = _spec_from_live(live, quantity="1")
    result = await ClosePreSendChecker().check(_leg(), spec, _session(), adapter)
    assert result.ok is True


@pytest.mark.parametrize(
    "error",
    [
        RateLimited("slow"),
        TimeoutError("late"),
        RuntimeError("unmapped"),
    ],
)
async def test_failing_read_is_never_ok(error: BaseException) -> None:
    reader = FailingReader(error)
    spec = build_close_spec(
        Position.model_validate(
            {
                "instrument": fake_instrument(),
                "side": PositionSide.LONG,
                "size": "1",
                "entry_price": "100",
                "mark_price": "100",
                "leverage": 5,
                "margin_mode": MarginMode.CROSS,
                "unrealized_pnl": "0",
            }
        ),
        20,
    )
    result = await ClosePreSendChecker().check(_leg(), spec, _session(), reader)
    assert result.ok is False
    assert result.reason_code == CHECK_FAILED
    assert reader.calls == 1


async def test_checker_calls_get_positions_only() -> None:
    adapter = fake_exchange()
    live = await _open_long(adapter, "1")
    reader = RecordingReader(adapter)
    result = await ClosePreSendChecker().check(
        _leg(), _spec_from_live(live), _session(), reader
    )
    assert result.ok is True
    assert reader.calls == ["get_positions"]
