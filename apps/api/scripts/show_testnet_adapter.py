"""Print a short Hyperliquid testnet summary through the read-only adapter.

The application never imports this. CI never runs it. It does not place orders,
it does not sign, and it never reads the API wallet private key. The only URL
it calls is the testnet info endpoint, through HyperliquidInfoClient.
"""

import asyncio
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

# Dev script only. Lets `python scripts/show_testnet_adapter.py` work from
# apps/api without PYTHONPATH. The path comes from this file, not the working directory.
_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import httpx  # noqa: E402
from pydantic import ValidationError  # noqa: E402

from pluri_api.domain.enums import ExchangeEnvironment  # noqa: E402
from pluri_api.domain.errors import TradingError  # noqa: E402
from pluri_api.domain.models import (  # noqa: E402
    Balance,
    ExchangeOrder,
    Fill,
    FundingPayment,
    Instrument,
    Position,
)
from pluri_api.exchanges.hyperliquid.adapter import HyperliquidAdapter  # noqa: E402
from pluri_api.exchanges.hyperliquid.info_client import (  # noqa: E402
    HyperliquidInfoClient,
    HyperliquidNetwork,
)
from pluri_api.exchanges.session import AdapterSession  # noqa: E402
from pluri_api.settings import HyperliquidTestnetMasterAddress  # noqa: E402

_ACCOUNT_LABEL = "testnet-readonly"


def plain_decimal(number: Decimal) -> str:
    return format(number, "f")


def format_trading_error(exc: TradingError) -> str:
    return f"{type(exc).__name__}: {exc.message}"


def format_instrument_count(count: int) -> str:
    return f"Instruments: {count}"


def format_usdc(balance: Balance) -> str:
    return (
        f"USDC equity: {plain_decimal(balance.equity)} "
        f"used margin {plain_decimal(balance.used_margin)}"
    )


def format_position(position: Position) -> str:
    """The mark price is the derived price already stored on the adapter position."""
    return (
        f"{position.instrument.canonical_symbol} {position.side.value} "
        f"size {plain_decimal(position.size)} "
        f"entry {plain_decimal(position.entry_price)} "
        f"mark {plain_decimal(position.mark_price)} "
        f"unrealized pnl {plain_decimal(position.unrealized_pnl)} "
        f"leverage {position.leverage} {position.margin_mode.value}"
    )


def format_open_order(order: ExchangeOrder) -> str:
    if order.limit_price is None:
        price = "none"
    else:
        price = plain_decimal(order.limit_price)
    reduce_only = "true" if order.reduce_only else "false"
    return (
        f"{order.instrument_symbol} {order.order_side.value} {order.order_type.value} "
        f"limit {price} {order.status.value} reduce-only {reduce_only}"
    )


def format_order_lookup(order: ExchangeOrder | None) -> str:
    if order is None:
        return "Order lookup: none"
    return f"Order lookup: {order.status.value} {order.raw_status}"


def format_fills(fills: list[Fill]) -> str:
    if not fills:
        return "Fills in the last 30 days: 0"
    oldest = min(fills, key=lambda item: item.timestamp).timestamp.isoformat()
    newest = max(fills, key=lambda item: item.timestamp).timestamp.isoformat()
    return f"Fills in the last 30 days: {len(fills)} oldest {oldest} newest {newest}"


def format_funding(payments: list[FundingPayment]) -> str:
    total = sum((item.amount for item in payments), Decimal("0"))
    return (
        f"Funding payments in the last 30 days: {len(payments)} sum {plain_decimal(total)}"
    )


def format_read_only(read_only: bool) -> str:
    return f"Read only: {read_only}"


def _usdc_balance(balances: list[Balance]) -> Balance | None:
    for balance in balances:
        if balance.asset == "USDC":
            return balance
    return None


def _instrument_for(order: ExchangeOrder, instruments: list[Instrument]) -> Instrument | None:
    for instrument in instruments:
        if instrument.canonical_symbol == order.instrument_symbol:
            return instrument
        if instrument.venue_symbol == order.instrument_symbol:
            return instrument
    return None


def _session() -> AdapterSession:
    return AdapterSession(
        account_ref=_ACCOUNT_LABEL,
        exchange_code="hyperliquid",
        environment=ExchangeEnvironment.TESTNET,
        secrets={},
    )


class _Failed:
    """A section failed. Its error line was already printed."""


_FAILED = _Failed()


async def _call(awaitable):
    try:
        return await awaitable
    except TradingError as exc:
        print(format_trading_error(exc))
        return _FAILED


async def _report(adapter: HyperliquidAdapter, session: AdapterSession) -> None:
    since = datetime.now(UTC) - timedelta(days=30)
    instruments = await _call(adapter.list_instruments(session))
    if instruments is not _FAILED:
        print(format_instrument_count(len(instruments)))
    balances = await _call(adapter.get_balances(session))
    if balances is not _FAILED:
        usdc = _usdc_balance(balances)
        if usdc is None:
            print("USDC equity: none")
        else:
            print(format_usdc(usdc))
    positions = await _call(adapter.get_positions(session))
    if positions is not _FAILED:
        if not positions:
            print("Positions: none")
        else:
            print("Positions:")
            for position in positions:
                print(f"  {format_position(position)}")
    orders = await _call(adapter.get_open_orders(session))
    if orders is not _FAILED:
        if not orders:
            print("Open orders: none")
        else:
            print("Open orders:")
            for order in orders:
                print(f"  {format_open_order(order)}")
            await _lookup_first_order(adapter, session, orders[0], instruments)
    fills = await _call(adapter.get_fills(session, since))
    if fills is not _FAILED:
        print(format_fills(fills))
    payments = await _call(adapter.get_funding_payments(session, since))
    if payments is not _FAILED:
        print(format_funding(payments))
    print(format_read_only(adapter.capabilities.read_only))


async def _lookup_first_order(
    adapter: HyperliquidAdapter,
    session: AdapterSession,
    order: ExchangeOrder,
    instruments: list[Instrument] | _Failed,
) -> None:
    listed = [] if instruments is _FAILED else instruments
    instrument = None if order.exchange_order_id is None else _instrument_for(order, listed)
    if order.exchange_order_id is None or instrument is None:
        print(format_order_lookup(None))
        return
    found = await _call(adapter.get_order_by_venue_id(session, instrument, order.exchange_order_id))
    if found is _FAILED:
        return
    print(format_order_lookup(found))


async def _run() -> None:
    try:
        address = HyperliquidTestnetMasterAddress().hl_testnet_master_address
    except ValidationError:
        print("The testnet master address is missing or invalid.")
        raise SystemExit(1) from None
    session = _session()
    # The info client has no close method. Closing this HTTP client closes it.
    async with httpx.AsyncClient() as http:
        info = HyperliquidInfoClient(HyperliquidNetwork.TESTNET, http)
        adapter = HyperliquidAdapter(HyperliquidNetwork.TESTNET, address, info)
        try:
            await _report(adapter, session)
        finally:
            await adapter.aclose()


if __name__ == "__main__":
    asyncio.run(_run())
