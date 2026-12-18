"""Measure the Hyperliquid testnet clock from one info Date header.

Read-only. No key. Testnet only. On success prints header_present yes,
offset_ms, round_trip_ms, and WITHIN_LIMIT or OUTSIDE_LIMIT. On failure
prints probe_failed and the reason word only. Never prints headers, bodies
or addresses. The application never imports this. CI never runs it.
"""

import asyncio
import sys
import time
from pathlib import Path

# Dev script only. Lets `python scripts/probe_hyperliquid_clock.py` work from
# apps/api without PYTHONPATH. The path comes from this file, not the working directory.
_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import httpx  # noqa: E402

from pluri_api.domain.errors import TradingError  # noqa: E402
from pluri_api.exchanges.hyperliquid.clock import (  # noqa: E402
    TESTNET_INFO_URL,
    ClockProbeError,
    ClockProbeFailure,
    probe_exchange_clock,
)
from pluri_api.exchanges.hyperliquid.info_client import HyperliquidNetwork  # noqa: E402

# Hard-coded. This script never calls mainnet.
_TESTNET_INFO_URL = "https://api.hyperliquid-testnet.xyz/info"
_MAX_SKEW_MS = 2000


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


async def _run() -> int:
    if TESTNET_INFO_URL != _TESTNET_INFO_URL:
        print(f"probe_failed {ClockProbeFailure.TRANSPORT.value}")
        return 1
    http = httpx.AsyncClient(timeout=10.0, follow_redirects=False)
    try:
        reading = await probe_exchange_clock(
            http,
            _now_ms,
            HyperliquidNetwork.TESTNET,
        )
    except ClockProbeError as exc:
        print(f"probe_failed {exc.reason.value}")
        return 1
    except TradingError:
        print(f"probe_failed {ClockProbeFailure.TRANSPORT.value}")
        return 1
    finally:
        await http.aclose()
    print("header_present yes")
    print(f"offset_ms {reading.offset_ms}")
    print(f"round_trip_ms {reading.round_trip_ms}")
    if abs(reading.offset_ms) <= _MAX_SKEW_MS:
        print("WITHIN_LIMIT")
    else:
        print("OUTSIDE_LIMIT")
    return 0


def main() -> None:
    raise SystemExit(asyncio.run(_run()))


if __name__ == "__main__":
    main()
