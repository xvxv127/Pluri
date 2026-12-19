"""Close planning rules. Pure. No store and no exchange."""

from decimal import Decimal

import pytest
from tests.engine.helpers import default_instrument

from pluri_api.domain.enums import (
    MarginMode,
    OrderSide,
    OrderType,
    PositionSide,
    TimeInForce,
)
from pluri_api.domain.models import Position
from pluri_api.engine.close_plan import (
    NO_POSITION,
    ClosePlanError,
    build_close_spec,
    plan_close_specs,
)


def _position(
    *,
    side: PositionSide = PositionSide.LONG,
    size: str = "2",
    tradable: bool = True,
) -> Position:
    instrument = default_instrument().model_copy(update={"api_tradable": tradable})
    return Position.model_validate(
        {
            "instrument": instrument,
            "side": side,
            "size": size,
            "entry_price": "100",
            "mark_price": "101",
            "leverage": 5,
            "margin_mode": MarginMode.CROSS,
            "unrealized_pnl": "0",
        }
    )


def test_long_close_is_reduce_only_market_sell_of_the_full_size() -> None:
    spec = build_close_spec(_position(side=PositionSide.LONG, size="2"), 25)
    assert spec.order_side is OrderSide.SELL
    assert spec.order_type is OrderType.MARKET
    assert spec.time_in_force is TimeInForce.IOC
    assert spec.reduce_only is True
    assert spec.quantity == Decimal("2")
    assert spec.max_slippage_bps == 25
    assert spec.position_side is PositionSide.LONG
    assert spec.limit_price is None


def test_short_close_is_reduce_only_market_buy() -> None:
    spec = build_close_spec(_position(side=PositionSide.SHORT, size="1.5"), 10)
    assert spec.order_side is OrderSide.BUY
    assert spec.position_side is PositionSide.SHORT
    assert spec.quantity == Decimal("1.5")


def test_zero_or_negative_size_is_refused() -> None:
    with pytest.raises(Exception):
        _position(size="0")
    with pytest.raises(ClosePlanError, match="positive position size"):
        build_close_spec(_position(size="1").model_copy(update={"size": Decimal("0")}), 10)


def test_missing_slippage_cap_is_refused() -> None:
    with pytest.raises(ClosePlanError, match="max_slippage_bps"):
        build_close_spec(_position(), None)


def test_non_perp_instrument_is_refused() -> None:
    with pytest.raises(ClosePlanError, match="perpetual"):
        build_close_spec(_position(tradable=False), 10)


def test_flat_account_is_no_position_and_gets_no_leg() -> None:
    planned = plan_close_specs(
        {"acct-1": _position(), "acct-2": None, "acct-3": _position(size="3")},
        20,
    )
    by_account = {item.account_ref: item for item in planned}
    assert by_account["acct-2"].spec is None
    assert by_account["acct-2"].reason_code == NO_POSITION
    assert by_account["acct-1"].spec is not None
    assert by_account["acct-3"].spec is not None
    assert by_account["acct-1"].reason_code is None
