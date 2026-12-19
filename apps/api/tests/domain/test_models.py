from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from pydantic import ValidationError

from pluri_api.domain.enums import (
    AccountStatus,
    CancelOutcome,
    LegPolicy,
    MarginMode,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionMode,
    PositionSide,
    RequestType,
    TimeInForce,
)
from pluri_api.domain.models import (
    Balance,
    CancelAllItem,
    CancelAllResult,
    ExchangeOrder,
    Fill,
    Instrument,
    OrderIntent,
    Position,
)

_INSTRUMENT = {
    "canonical_symbol": "BTC-USD",
    "exchange_code": "hl",
    "venue_symbol": "BTC",
    "tick_size": "0.1",
    "lot_size": "0.001",
    "min_notional": "10",
    "max_leverage": 50,
    "contract_multiplier": "1",
    "margin_asset": "USDC",
    "api_tradable": True,
}


def test_enums_are_their_names() -> None:
    assert PositionSide.LONG == "LONG"
    assert PositionSide.SHORT == "SHORT"
    assert list(OrderSide) == [OrderSide.BUY, OrderSide.SELL]
    assert list(OrderType) == [OrderType.MARKET, OrderType.LIMIT]
    assert list(TimeInForce) == [TimeInForce.GTC, TimeInForce.IOC, TimeInForce.ALO]
    assert list(MarginMode) == [MarginMode.CROSS, MarginMode.ISOLATED]
    assert list(PositionMode) == [PositionMode.ONE_WAY, PositionMode.HEDGE]
    assert AccountStatus.AUTH_FAILED == "AUTH_FAILED"
    assert AccountStatus.AGENT_EXPIRED == "AGENT_EXPIRED"
    assert list(RequestType) == [
        RequestType.OPEN,
        RequestType.CLOSE,
        RequestType.CANCEL,
        RequestType.CANCEL_ALL,
        RequestType.SET_LEVERAGE,
    ]
    assert list(LegPolicy) == [LegPolicy.LEAVE_FILLED, LegPolicy.UNWIND_ON_FAILURE]
    assert list(OrderStatus) == [
        OrderStatus.OPEN,
        OrderStatus.PARTIALLY_FILLED,
        OrderStatus.FILLED,
        OrderStatus.CANCELLED,
        OrderStatus.REJECTED,
        OrderStatus.EXPIRED,
        OrderStatus.UNKNOWN,
    ]


def test_instrument_serializes_decimals_as_strings() -> None:
    instrument = Instrument.model_validate({**_INSTRUMENT, "tick_size": 1, "lot_size": "0.001"})
    dumped = instrument.model_dump(mode="json")
    assert dumped["tick_size"] == "1"
    assert dumped["lot_size"] == "0.001"
    assert dumped["contract_multiplier"] == "1"
    assert isinstance(instrument.tick_size, Decimal)
    with pytest.raises(ValidationError):
        instrument.tick_size = Decimal("2")


@pytest.mark.parametrize(
    "field",
    ["tick_size", "lot_size", "min_notional", "contract_multiplier"],
)
def test_instrument_rejects_floats(field: str) -> None:
    payload = {**_INSTRUMENT, field: 0.1}
    with pytest.raises(ValidationError):
        Instrument.model_validate(payload)


def test_instrument_rejects_non_positive_sizes() -> None:
    with pytest.raises(ValidationError):
        Instrument.model_validate({**_INSTRUMENT, "tick_size": "0"})
    with pytest.raises(ValidationError):
        Instrument.model_validate({**_INSTRUMENT, "max_leverage": 0})
    with pytest.raises(ValidationError):
        Instrument.model_validate({**_INSTRUMENT, "max_leverage": True})
    with pytest.raises(ValidationError):
        Instrument.model_validate({**_INSTRUMENT, "max_leverage": 1.5})


def test_balance_allows_negative_equity_and_available_margin() -> None:
    balance = Balance.model_validate(
        {
            "account_ref": "acct-1",
            "asset": "USDC",
            "equity": "-1.5",
            "available_margin": "-1",
            "used_margin": 2,
        }
    )
    assert balance.model_dump(mode="json")["equity"] == "-1.5"
    assert balance.available_margin == Decimal("-1")
    assert balance.used_margin == Decimal("2")
    missing = Balance.model_validate(
        {"account_ref": "acct-1", "asset": "USDC", "equity": "10", "used_margin": "0"}
    )
    assert missing.available_margin is None
    with pytest.raises(ValidationError):
        Balance.model_validate(
            {
                "account_ref": "acct-1",
                "asset": "USDC",
                "equity": "10",
                "available_margin": 1.5,
                "used_margin": "0",
            }
        )
    with pytest.raises(ValidationError):
        Balance.model_validate(
            {
                "account_ref": "acct-1",
                "asset": "USDC",
                "equity": "1",
                "available_margin": "0",
                "used_margin": "-1",
            }
        )
    with pytest.raises(ValidationError):
        Balance.model_validate(
            {
                "account_ref": "acct-1",
                "asset": "USDC",
                "equity": 1.5,
                "available_margin": "0",
                "used_margin": "0",
            }
        )


def _position(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "instrument": _INSTRUMENT,
        "side": "LONG",
        "size": "0.01",
        "entry_price": "100",
        "mark_price": "110",
        "leverage": 5,
        "margin_mode": "CROSS",
        "liquidation_price": "80",
        "unrealized_pnl": "-2.5",
    }
    payload.update(overrides)
    return payload


def test_position_prices_must_be_positive() -> None:
    position = Position.model_validate(_position())
    assert position.side is PositionSide.LONG
    assert position.unrealized_pnl == Decimal("-2.5")
    assert position.model_dump(mode="json")["entry_price"] == "100"
    with pytest.raises(ValidationError):
        Position.model_validate(_position(size="0"))
    with pytest.raises(ValidationError):
        Position.model_validate(_position(mark_price="-1"))
    with pytest.raises(ValidationError):
        Position.model_validate(_position(liquidation_price=0))
    with pytest.raises(ValidationError):
        Position.model_validate(_position(entry_price=100.5))


def _intent(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "client_order_id": "abc123",
        "instrument": _INSTRUMENT,
        "order_side": "BUY",
        "order_type": "LIMIT",
        "quantity": "0.01",
        "limit_price": "100",
        "time_in_force": "GTC",
        "reduce_only": False,
        "leverage": 3,
        "take_profit": "120",
        "stop_loss": "90",
    }
    payload.update(overrides)
    return payload


def test_limit_order_requires_a_price_and_market_forbids_one() -> None:
    limit_order = OrderIntent.model_validate(_intent())
    assert limit_order.order_type is OrderType.LIMIT
    assert limit_order.model_dump(mode="json")["quantity"] == "0.01"
    market = OrderIntent.model_validate(_intent(order_type="MARKET", limit_price=None))
    assert market.limit_price is None
    with pytest.raises(ValidationError, match="requires limit_price"):
        OrderIntent.model_validate(_intent(limit_price=None))
    with pytest.raises(ValidationError, match="must not have limit_price"):
        OrderIntent.model_validate(_intent(order_type="MARKET"))
    with pytest.raises(ValidationError):
        OrderIntent.model_validate(_intent(quantity="-1"))
    with pytest.raises(ValidationError):
        OrderIntent.model_validate(_intent(stop_loss="0"))
    with pytest.raises(ValidationError):
        OrderIntent.model_validate(_intent(quantity=0.01))
    with pytest.raises(ValidationError, match="only allowed on a MARKET"):
        OrderIntent.model_validate(_intent(max_slippage_bps=10))
    with pytest.raises(ValidationError, match="cannot exceed 1000"):
        OrderIntent.model_validate(
            _intent(order_type="MARKET", limit_price=None, max_slippage_bps=1001)
        )
    allowed = OrderIntent.model_validate(
        _intent(order_type="MARKET", limit_price=None, max_slippage_bps=1000)
    )
    assert allowed.max_slippage_bps == 1000
    with pytest.raises(ValidationError, match="cannot use ALO"):
        OrderIntent.model_validate(
            _intent(order_type="MARKET", limit_price=None, time_in_force="ALO")
        )


def _reported_order(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "instrument_symbol": "BTC-USD",
        "order_side": "BUY",
        "order_type": "LIMIT",
        "reduce_only": False,
        "client_order_id": "abc123",
        "status": "OPEN",
        "quantity": "1",
        "filled_quantity": "0",
        "raw_status": "resting",
    }
    payload.update(overrides)
    return payload


def _reported_fill(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "exchange_trade_id": "t-1",
        "exchange_order_id": "oid-1",
        "instrument_symbol": "BTC-USD",
        "order_side": "BUY",
        "client_order_id": "abc123",
        "price": "100",
        "quantity": "0.01",
        "fee": "0",
        "fee_asset": "USDC",
        "is_maker": False,
        "timestamp": "2026-12-06T08:00:00Z",
    }
    payload.update(overrides)
    return payload


def test_exchange_order_and_fill() -> None:
    order = ExchangeOrder.model_validate(
        _reported_order(exchange_order_id=None, average_price=None, limit_price="100")
    )
    assert order.instrument_symbol == "BTC-USD"
    assert order.order_side is OrderSide.BUY
    assert order.limit_price == Decimal("100")
    assert order.time_in_force is None
    assert order.created_at is None
    assert order.filled_quantity == Decimal("0")
    assert order.model_dump(mode="json")["filled_quantity"] == "0"
    with pytest.raises(ValidationError):
        ExchangeOrder.model_validate(_reported_order(filled_quantity="-1", raw_status="bad"))
    with pytest.raises(ValidationError):
        ExchangeOrder.model_validate(_reported_order(filled_quantity=0.5, raw_status="bad"))
    with pytest.raises(ValidationError, match="timezone-aware UTC"):
        ExchangeOrder.model_validate(
            _reported_order(created_at=datetime(2026, 12, 6, 8, 0))
        )

    fill = Fill.model_validate(
        _reported_fill(price="100.5", fee="0.02", is_maker=True)
    )
    rebate = Fill.model_validate(
        _reported_fill(price="100.5", fee="-0.01", is_maker=True)
    )
    assert fill.instrument_symbol == "BTC-USD"
    assert fill.order_side is OrderSide.BUY
    assert rebate.fee == Decimal("-0.01")
    assert fill.timestamp == datetime(2026, 12, 6, 8, 0, tzinfo=UTC)
    assert fill.model_dump(mode="json")["price"] == "100.5"
    with pytest.raises(ValidationError, match="timezone-aware UTC"):
        Fill.model_validate(_reported_fill(timestamp="2026-12-06T08:00:00"))
    with pytest.raises(ValidationError, match="timezone-aware UTC"):
        Fill.model_validate(
            _reported_fill(
                timestamp=datetime(2026, 12, 6, 8, 0, tzinfo=timezone(timedelta(hours=1)))
            )
        )
    with pytest.raises(ValidationError):
        Fill.model_validate(_reported_fill(price="0"))


def test_extra_fields_are_rejected() -> None:
    with pytest.raises(ValidationError):
        Instrument.model_validate({**_INSTRUMENT, "note": "extra"})


@pytest.mark.parametrize(
    "client_order_id",
    [123, "bad id", "bad.id", "a" * 65, ""],
)
def test_short_ids_reject_bad_values(client_order_id: object) -> None:
    with pytest.raises(ValidationError):
        OrderIntent.model_validate(_intent(client_order_id=client_order_id))
    with pytest.raises(ValidationError):
        Fill.model_validate(_reported_fill(exchange_trade_id=client_order_id))


def test_short_id_accepts_64_characters() -> None:
    order = OrderIntent.model_validate(_intent(client_order_id="a" * 64))
    assert order.client_order_id == "a" * 64


def test_reported_orders_and_fills_may_omit_the_client_id() -> None:
    order = ExchangeOrder.model_validate(
        _reported_order(exchange_order_id="oid-1", client_order_id=None)
    )
    assert order.client_order_id is None
    fill = Fill.model_validate(_reported_fill(client_order_id=None))
    assert fill.client_order_id is None
    assert fill.exchange_order_id == "oid-1"
    with pytest.raises(ValidationError):
        ExchangeOrder.model_validate(_reported_order(client_order_id=""))
    with pytest.raises(ValidationError):
        ExchangeOrder.model_validate(_reported_order(client_order_id="bad id"))
    with pytest.raises(ValidationError):
        Fill.model_validate(_reported_fill(client_order_id=None, exchange_order_id=None))
    with pytest.raises(ValidationError):
        OrderIntent.model_validate(_intent(client_order_id=None))


def test_text_over_128_characters_is_rejected() -> None:
    with pytest.raises(ValidationError):
        Instrument.model_validate({**_INSTRUMENT, "canonical_symbol": "a" * 129})


def test_exchange_order_filled_quantity_rules() -> None:
    filled = ExchangeOrder.model_validate(
        _reported_order(status="FILLED", filled_quantity="1", raw_status="done")
    )
    assert filled.status is OrderStatus.FILLED
    with pytest.raises(ValidationError, match="cannot exceed quantity"):
        ExchangeOrder.model_validate(
            _reported_order(filled_quantity="1.1", raw_status="bad")
        )
    with pytest.raises(ValidationError, match="equal to quantity"):
        ExchangeOrder.model_validate(
            _reported_order(status="FILLED", filled_quantity="0.4", raw_status="bad")
        )
    with pytest.raises(ValidationError):
        ExchangeOrder.model_validate(_reported_order(raw_status="x" * 129))


def _cancel_item(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "exchange_order_id": "9001",
        "client_order_id": "abc123",
        "instrument": _INSTRUMENT,
        "outcome": "UNKNOWN",
        "conclusive_after_ms": 1_800_000,
        "reason": None,
    }
    payload.update(overrides)
    return payload


def test_cancel_all_unknown_with_conclusive_time_is_accepted() -> None:
    item = CancelAllItem.model_validate(_cancel_item())
    assert item.outcome is CancelOutcome.UNKNOWN
    assert item.conclusive_after_ms == 1_800_000


def test_cancel_all_conclusive_time_on_cancelled_is_rejected() -> None:
    with pytest.raises(ValidationError, match="only when outcome is UNKNOWN"):
        CancelAllItem.model_validate(
            _cancel_item(outcome="CANCELLED", conclusive_after_ms=1_800_000)
        )


def test_cancel_all_conclusive_time_rejects_bool_and_negative() -> None:
    with pytest.raises(ValidationError):
        CancelAllItem.model_validate(_cancel_item(conclusive_after_ms=True))
    with pytest.raises(ValidationError):
        CancelAllItem.model_validate(_cancel_item(conclusive_after_ms=-1))


def test_cancel_all_empty_reason_is_rejected() -> None:
    with pytest.raises(ValidationError, match="empty string"):
        CancelAllItem.model_validate(_cancel_item(reason=""))


def test_cancel_all_result_skipped_count_defaults_to_zero() -> None:
    result = CancelAllResult(items=[], local_unresolved=False)
    assert result.skipped_unsupported_orders == 0


def test_cancel_all_result_skipped_count_accepts_a_plain_int() -> None:
    result = CancelAllResult(
        items=[],
        local_unresolved=False,
        skipped_unsupported_orders=2,
    )
    assert result.skipped_unsupported_orders == 2


@pytest.mark.parametrize("value", [True, False, -1, 1.5, "1"])
def test_cancel_all_result_skipped_count_rejects_bool_and_non_ints(value: object) -> None:
    with pytest.raises(ValidationError, match="skipped_unsupported_orders"):
        CancelAllResult.model_validate(
            {
                "items": [],
                "local_unresolved": False,
                "skipped_unsupported_orders": value,
            }
        )


def test_cancel_all_still_open_returns_non_cancelled_items() -> None:
    cancelled = CancelAllItem.model_validate(
        _cancel_item(outcome="CANCELLED", conclusive_after_ms=None)
    )
    rejected = CancelAllItem.model_validate(
        _cancel_item(
            exchange_order_id="9002",
            outcome="REJECTED",
            conclusive_after_ms=None,
            reason="still open",
        )
    )
    unknown = CancelAllItem.model_validate(_cancel_item(exchange_order_id="9003"))
    result = CancelAllResult(
        items=[cancelled, rejected, unknown],
        local_unresolved=False,
    )
    assert [item.exchange_order_id for item in result.still_open()] == ["9002", "9003"]
