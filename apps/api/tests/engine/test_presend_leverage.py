"""SET_LEVERAGE pre-send checks. SIMULATED reads only. No network."""

from __future__ import annotations

from decimal import Decimal
from uuid import UUID

import pytest
from pydantic import SecretStr
from tests.engine.executor_support import fake_instrument, pending_exec_leg

from pluri_api.domain.enums import (
    ExchangeEnvironment,
    MarginMode,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionSide,
    TimeInForce,
)
from pluri_api.domain.errors import RateLimited, ValidationFailed
from pluri_api.domain.models import ExchangeOrder, LeverageSetting, Position
from pluri_api.engine.models import Leg
from pluri_api.engine.presend import (
    ALREADY_SET,
    CHECK_FAILED,
    LEVERAGE_OUT_OF_RANGE,
    OPEN_ORDERS,
    POSITION_OPEN,
    LeverageReader,
    SetLeverageChecker,
)
from pluri_api.engine.specs import SetLeverageSpec
from pluri_api.exchanges.session import AdapterSession

LEG_ID = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbb20")
REQUEST = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaa20")


def _session() -> AdapterSession:
    return AdapterSession(
        account_ref="acct-1",
        exchange_code="fake",
        environment=ExchangeEnvironment.TESTNET,
        secrets={"api_key": SecretStr("test-only-secret")},
    )


def _spec(*, leverage: int = 5, margin_mode: MarginMode = MarginMode.CROSS) -> SetLeverageSpec:
    return SetLeverageSpec(
        instrument=fake_instrument(),
        leverage=leverage,
        margin_mode=margin_mode,
    )


def _leg() -> Leg:
    return pending_exec_leg(request_id=REQUEST, leg_id=LEG_ID)


def _position() -> Position:
    return Position.model_validate(
        {
            "instrument": fake_instrument(),
            "side": PositionSide.LONG,
            "size": Decimal("0.001"),
            "entry_price": "100",
            "mark_price": "100",
            "leverage": 5,
            "margin_mode": MarginMode.CROSS,
            "unrealized_pnl": "0",
        }
    )


def _order(symbol: str = "FAKE-AAA") -> ExchangeOrder:
    return ExchangeOrder.model_validate(
        {
            "exchange_order_id": "oid-1",
            "client_order_id": "open1",
            "instrument_symbol": symbol,
            "order_side": OrderSide.BUY,
            "order_type": OrderType.LIMIT,
            "reduce_only": False,
            "limit_price": Decimal("12.5"),
            "time_in_force": TimeInForce.GTC,
            "status": OrderStatus.OPEN,
            "quantity": Decimal("1"),
            "filled_quantity": Decimal("0"),
            "raw_status": "OPEN",
        }
    )


class ScriptedLeverageReads:
    """TEST ONLY. Scripted leverage reads. Cannot set leverage."""

    def __init__(
        self,
        *,
        positions: list[object] | None = None,
        orders: list[object] | None = None,
        live: object | None = None,
        positions_error: BaseException | None = None,
        orders_error: BaseException | None = None,
        leverage_error: BaseException | None = None,
    ) -> None:
        self.positions = [] if positions is None else positions
        self.orders = [] if orders is None else orders
        self.live = (
            LeverageSetting(leverage=1, margin_mode=MarginMode.CROSS) if live is None else live
        )
        self.positions_error = positions_error
        self.orders_error = orders_error
        self.leverage_error = leverage_error
        self.set_calls = 0

    async def get_positions(self, session):
        del session
        if self.positions_error is not None:
            raise self.positions_error
        return list(self.positions)

    async def get_open_orders(self, session):
        del session
        if self.orders_error is not None:
            raise self.orders_error
        return list(self.orders)

    async def get_leverage(self, session, instrument):
        del session, instrument
        if self.leverage_error is not None:
            raise self.leverage_error
        return self.live

    async def set_leverage(self, *args, **kwargs):
        del args, kwargs
        self.set_calls += 1
        raise AssertionError("checker must not call set_leverage")


def test_leverage_reader_cannot_set_or_place() -> None:
    assert "set_leverage" not in LeverageReader.__dict__
    assert "place_order" not in LeverageReader.__dict__
    assert "cancel_order" not in LeverageReader.__dict__
    assert "close_position" not in LeverageReader.__dict__


async def test_clean_account_passes() -> None:
    result = await SetLeverageChecker().check(
        _leg(), _spec(), _session(), ScriptedLeverageReads()
    )
    assert result.ok is True


async def test_any_position_on_the_market_is_position_open() -> None:
    result = await SetLeverageChecker().check(
        _leg(),
        _spec(),
        _session(),
        ScriptedLeverageReads(positions=[_position()]),
    )
    assert result.ok is False
    assert result.reason_code == POSITION_OPEN


async def test_open_order_on_the_same_market_is_open_orders() -> None:
    result = await SetLeverageChecker().check(
        _leg(),
        _spec(),
        _session(),
        ScriptedLeverageReads(orders=[_order()]),
    )
    assert result.reason_code == OPEN_ORDERS


async def test_open_order_on_another_market_does_not_block() -> None:
    result = await SetLeverageChecker().check(
        _leg(),
        _spec(),
        _session(),
        ScriptedLeverageReads(orders=[_order("FAKE-BBB")]),
    )
    assert result.ok is True


async def test_already_equal_is_already_set() -> None:
    result = await SetLeverageChecker().check(
        _leg(),
        _spec(),
        _session(),
        ScriptedLeverageReads(
            live=LeverageSetting(leverage=5, margin_mode=MarginMode.CROSS)
        ),
    )
    assert result.reason_code == ALREADY_SET


async def test_above_instrument_maximum_is_out_of_range() -> None:
    result = await SetLeverageChecker().check(
        _leg(),
        _spec(leverage=51),
        _session(),
        ScriptedLeverageReads(),
    )
    assert result.reason_code == LEVERAGE_OUT_OF_RANGE


@pytest.mark.parametrize(
    "adapter",
    [
        ScriptedLeverageReads(positions_error=TimeoutError("late")),
        ScriptedLeverageReads(orders_error=RateLimited("slow")),
        ScriptedLeverageReads(leverage_error=ValidationFailed("bad")),
        ScriptedLeverageReads(positions=["not-a-position"]),
        ScriptedLeverageReads(orders=["not-an-order"]),
        ScriptedLeverageReads(live="not-a-setting"),
    ],
)
async def test_every_failed_read_is_check_failed(adapter: ScriptedLeverageReads) -> None:
    result = await SetLeverageChecker().check(_leg(), _spec(), _session(), adapter)
    assert result.ok is False
    assert result.reason_code == CHECK_FAILED
    assert adapter.set_calls == 0
