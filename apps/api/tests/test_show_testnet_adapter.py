"""Formatting for the testnet adapter viewer. No network and no real address."""

import importlib.util
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from pluri_api.domain.enums import (
    MarginMode,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionSide,
)
from pluri_api.domain.errors import ValidationFailed
from pluri_api.domain.models import (
    Balance,
    ExchangeOrder,
    Fill,
    FundingPayment,
    Instrument,
    Position,
)

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "show_testnet_adapter.py"


def _script():
    spec = importlib.util.spec_from_file_location("show_testnet_adapter", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _instrument() -> Instrument:
    return Instrument(
        canonical_symbol="ETH",
        exchange_code="hyperliquid",
        venue_symbol="ETH",
        tick_size=Decimal("0.1"),
        lot_size=Decimal("0.001"),
        min_notional=Decimal("0"),
        max_leverage=20,
        contract_multiplier=Decimal("1"),
        margin_asset="USDC",
        api_tradable=True,
    )


def _order(**updates: object) -> ExchangeOrder:
    values: dict[str, object] = {
        "exchange_order_id": "15",
        "client_order_id": None,
        "instrument_symbol": "ETH",
        "order_side": OrderSide.BUY,
        "order_type": OrderType.LIMIT,
        "reduce_only": False,
        "limit_price": Decimal("1442.5"),
        "time_in_force": None,
        "created_at": None,
        "status": OrderStatus.OPEN,
        "quantity": Decimal("0.01"),
        "filled_quantity": Decimal("0"),
        "average_price": None,
        "raw_status": "open",
    }
    values.update(updates)
    return ExchangeOrder.model_validate(values)


def test_formats_balances_positions_orders_and_history() -> None:
    module = _script()
    balance = Balance(
        account_ref="testnet-readonly",
        asset="USDC",
        equity=Decimal("998.962361"),
        available_margin=None,
        used_margin=Decimal("0.446183"),
    )
    position = Position(
        instrument=_instrument(),
        side=PositionSide.LONG,
        size=Decimal("0.0062"),
        entry_price=Decimal("1442.5"),
        mark_price=Decimal("1439.3"),
        leverage=20,
        margin_mode=MarginMode.CROSS,
        liquidation_price=None,
        unrealized_pnl=Decimal("-0.01984"),
    )
    older = datetime(2026, 12, 1, tzinfo=UTC)
    newer = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
    fill = Fill(
        exchange_trade_id="10",
        exchange_order_id="15",
        client_order_id=None,
        instrument_symbol="ETH",
        order_side=OrderSide.SELL,
        price=Decimal("1442"),
        quantity=Decimal("0.01"),
        fee=Decimal("0.001"),
        fee_asset="USDC",
        is_maker=False,
        timestamp=newer,
    )
    older_fill = fill.model_copy(
        update={"exchange_trade_id": "9", "timestamp": older, "order_side": OrderSide.BUY}
    )
    payments = [
        FundingPayment(
            instrument_symbol="ETH",
            timestamp=older,
            amount=Decimal("-0.000111"),
            rate=Decimal("0.0000125"),
        ),
        FundingPayment(
            instrument_symbol="ETH",
            timestamp=newer,
            amount=Decimal("0.000050"),
            rate=Decimal("0.00001"),
        ),
    ]
    lines = [
        module.format_instrument_count(229),
        module.format_usdc(balance),
        module.format_position(position),
        module.format_open_order(_order()),
        module.format_open_order(_order(limit_price=None, order_type=OrderType.MARKET)),
        module.format_order_lookup(_order(status=OrderStatus.OPEN, raw_status="open")),
        module.format_order_lookup(None),
        module.format_fills([fill, older_fill]),
        module.format_fills([]),
        module.format_funding(payments),
        module.format_read_only(True),
        module.format_trading_error(ValidationFailed("account mode is not supported yet")),
    ]
    text = "\n".join(lines)
    assert "Instruments: 229" in text
    assert "USDC equity: 998.962361 used margin 0.446183" in text
    assert "ETH LONG size 0.0062 entry 1442.5 mark 1439.3" in text
    assert "unrealized pnl -0.01984 leverage 20 CROSS" in text
    assert "ETH BUY LIMIT limit 1442.5 OPEN reduce-only false" in text
    assert "ETH BUY MARKET limit none OPEN reduce-only false" in text
    assert "Order lookup: OPEN open" in text
    assert "Order lookup: none" in text
    assert "Fills in the last 30 days: 2 oldest" in text
    assert older.isoformat() in text
    assert newer.isoformat() in text
    assert "Fills in the last 30 days: 0" in text
    assert "Funding payments in the last 30 days: 2 sum -0.000061" in text
    assert "Read only: True" in text
    assert "ValidationFailed: account mode is not supported yet" in text
    assert "0x" not in text
    assert "15" not in module.format_order_lookup(_order())


def test_viewer_script_does_not_name_the_private_key() -> None:
    text = _SCRIPT.read_text(encoding="utf-8")
    assert "HL_TESTNET_AGENT_PRIVATE_KEY" not in text
    assert "HyperliquidTestnetSecrets" not in text
    assert "testnet-readonly" in text
