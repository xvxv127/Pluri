"""Print a short summary of the Hyperliquid testnet account.

The application never imports this. CI never runs it. It does not place orders,
it does not sign, and it never reads the API wallet private key. The only URL
it calls is the testnet info endpoint.
"""

import asyncio
import math
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

# Dev script only. Lets `python scripts/show_testnet_account.py` work from
# apps/api without PYTHONPATH. The path comes from this file, not the working directory.
_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import httpx  # noqa: E402
from pydantic import ValidationError  # noqa: E402

from pluri_api.domain.errors import TradingError  # noqa: E402
from pluri_api.exchanges.hyperliquid.account import (  # noqa: E402
    agent_seconds_left,
    parse_account_abstraction,
    parse_extra_agents,
    parse_fills,
    parse_funding,
    parse_open_orders,
    parse_perp_state,
    parse_rate_limit,
    parse_spot_balances,
    unified_equity_usdc,
)
from pluri_api.exchanges.hyperliquid.info_client import (  # noqa: E402
    HyperliquidInfoClient,
    HyperliquidNetwork,
)
from pluri_api.settings import HyperliquidTestnetMasterAddress  # noqa: E402


def _plain(number: Decimal) -> str:
    return format(number, "f")


async def _run() -> None:
    try:
        settings = HyperliquidTestnetMasterAddress()
    except ValidationError:
        print("The testnet master address is missing or invalid.")
        raise SystemExit(1) from None
    address = settings.hl_testnet_master_address
    now = datetime.now(UTC)
    # userFunding requires a start time. Keep the window to 30 days.
    funding_start = int(now.timestamp() * 1000) - 30 * 24 * 60 * 60 * 1000
    async with httpx.AsyncClient() as http:
        client = HyperliquidInfoClient(HyperliquidNetwork.TESTNET, http)
        try:
            abstraction = await client.post_info("userAbstraction", user=address)
            spot_raw = await client.post_info("spotClearinghouseState", user=address)
            perp_raw = await client.post_info("clearinghouseState", user=address)
            orders_raw = await client.post_info("frontendOpenOrders", user=address)
            fills_raw = await client.post_info("userFills", user=address)
            funding_raw = await client.post_info(
                "userFunding",
                user=address,
                startTime=funding_start,
            )
            limit_raw = await client.post_info("userRateLimit", user=address)
            agents_raw = await client.post_info("extraAgents", user=address)
        except TradingError as exc:
            print(exc.message)
            raise SystemExit(1) from None
    mode = parse_account_abstraction(abstraction)
    spot = parse_spot_balances(spot_raw)
    equity = unified_equity_usdc(spot, mode)
    perp = parse_perp_state(perp_raw)
    orders = parse_open_orders(orders_raw)
    fills = parse_fills(fills_raw)
    parse_funding(funding_raw)
    limit = parse_rate_limit(limit_raw)
    agents = parse_extra_agents(agents_raw)
    print(f"Account mode: {mode.value}")
    print(f"USDC equity: {_plain(equity)}")
    if not perp.positions:
        print("Positions: none")
    else:
        print("Positions:")
        for position in perp.positions:
            print(
                f"  {position.coin} {position.side.value} size {_plain(position.size)} "
                f"entry {_plain(position.entry_price)} "
                f"unrealized pnl {_plain(position.unrealized_pnl)}"
            )
    print(f"Open orders: {len(orders)}")
    print(f"Fills: {len(fills)}")
    print(f"Rate limit: {limit.requests_used} used of {limit.requests_cap}")
    if not agents:
        print("API wallets: none")
        return
    print("API wallets:")
    for agent in agents:
        days = math.floor(agent_seconds_left(agent, now) / 86400)
        print(f"  {agent.name}: {days} days left")


if __name__ == "__main__":
    asyncio.run(_run())
