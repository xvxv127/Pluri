"""Live testnet check for the Hyperliquid adapter. Dry run unless --run is given.

The application never imports this. Testnet only. Nothing is sent unless --run
is given. Stages 2, 3, 4, 5, 6 and 7 also need --allow-orders. The key, addresses, order
ids, venue ids and raw replies are never printed. CI never runs this.
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, ROUND_UP, Decimal
from pathlib import Path
from typing import Protocol
from uuid import UUID, uuid4

_API_ROOT = Path(__file__).resolve().parents[1]
_SRC = _API_ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import httpx  # noqa: E402
from eth_account import Account  # noqa: E402
from pydantic import SecretStr, ValidationError  # noqa: E402

from pluri_api.domain.enums import (  # noqa: E402
    CancelOutcome,
    ExchangeEnvironment,
    MarginMode,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionSide,
    TimeInForce,
)
from pluri_api.domain.errors import (  # noqa: E402
    AuthFailed,
    ExchangeDown,
    ExchangeRejected,
    InsufficientMargin,
    TradingError,
    UnknownOutcome,
    ValidationFailed,
)
from pluri_api.domain.ids import derive_client_order_id  # noqa: E402
from pluri_api.domain.models import (  # noqa: E402
    CancelAllResult,
    ExchangeOrder,
    Instrument,
    OrderIntent,
)
from pluri_api.exchanges.hyperliquid.account import (  # noqa: E402
    AccountMode,
    ActiveAssetLeverage,
    LeverageType,
    agent_seconds_left,
    parse_account_abstraction,
    parse_active_asset_data,
    parse_extra_agents,
)
from pluri_api.exchanges.hyperliquid.adapter import (  # noqa: E402
    AGENT_SECRET_NAME,
    HyperliquidAdapter,
)
from pluri_api.exchanges.hyperliquid.clock import (  # noqa: E402
    ClockProbeError,
    ClockSkewGuard,
    probe_exchange_clock,
)
from pluri_api.exchanges.hyperliquid.exchange_client import (  # noqa: E402
    TESTNET_EXCHANGE_URL,
    HyperliquidExchangeClient,
)
from pluri_api.exchanges.hyperliquid.info_client import (  # noqa: E402
    INFO_URLS,
    HyperliquidInfoClient,
    HyperliquidNetwork,
)
from pluri_api.exchanges.hyperliquid.instruments import (  # noqa: E402
    PriceDirection,
    is_valid_price,
    is_valid_size,
    parse_universe,
    round_price,
)
from pluri_api.exchanges.hyperliquid.nonce import NonceManager  # noqa: E402
from pluri_api.exchanges.session import AdapterSession  # noqa: E402
from pluri_api.settings import HyperliquidTestnetSecrets  # noqa: E402

TESTNET_INFO_URL = "https://api.hyperliquid-testnet.xyz/info"
ALLOWED_URLS = frozenset({TESTNET_INFO_URL, TESTNET_EXCHANGE_URL})
MAINNET_MARKERS = (
    "https://api.hyperliquid.xyz",
    "hyperliquid.xyz/info",
    "hyperliquid.xyz/exchange",
)
_TARGET_NOTIONAL = Decimal("12")
_MIN_NOTIONAL = Decimal("10")
_STAGE2_FRACTION = Decimal("0.80")
_STAGE6_FRACTION_NEAR = Decimal("0.80")
_STAGE6_FRACTION_FAR = Decimal("0.79")
_STAGE4_FRACTION = Decimal("0.50")
_STAGE4_MIN_NOTIONAL = Decimal("100000")
_STAGE4_EQUITY_MULT = Decimal("200")
_STAGE5_TARGET = 5
_STAGE7_NOTIONAL = Decimal("24")
_STAGE7_HALF_NOTIONAL = Decimal("12")
_DAY_SECONDS = 86_400
_FILL_LOOKBACK = timedelta(days=7)
_OX_HEX = re.compile(r"(?i)0x[0-9a-f]+")
_LONG_DIGITS = re.compile(r"\d{6,}")
_LEG_STAGE2 = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1")
_LEG_STAGE3_BUY = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa2")
_LEG_STAGE3_SELL = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa3")
_LEG_STAGE3_FLATTEN = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa4")
_LEG_STAGE4_MARGIN = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa5")
_LEG_STAGE4_AGENT = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa6")
_LEG_STAGE6_NEAR = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa7")
_LEG_STAGE6_FAR = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa8")
_LEG_STAGE7_OPEN = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa9")
_LEG_STAGE7_PARTIAL = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaa10")
_LEG_STAGE7_FULL = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaa11")
_LEG_STAGE7_NONE_SLIP = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaa12")
_LEG_STAGE7_FLAT = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaa13")
_LEG_STAGE7_CLEANUP = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaa14")
_TERMINAL = frozenset(
    {
        OrderStatus.CANCELLED,
        OrderStatus.FILLED,
        OrderStatus.REJECTED,
    }
)
Output = Callable[[object], None]
Clock = Callable[[], int]


class InfoReader(Protocol):
    async def post_info(self, request_type: str, **params: object) -> object: ...


@dataclass
class CheckRuntime:
    """Adapter and helpers for one live or simulated run."""

    adapter: HyperliquidAdapter
    session: AdapterSession
    info: InfoReader
    master: str
    probe: Callable[[], Awaitable[object]]
    close: Callable[[], Awaitable[None]]
    simulated: bool = False
    agent_address: str = ""
    pause: Callable[[], Awaitable[None]] | None = None
    ms_clock: Clock | None = None
    sleep: Callable[[float], Awaitable[None]] | None = None
    send_count: Callable[[], int] | None = None


@dataclass
class CheckLog:
    lines: list[str] = field(default_factory=list)
    failed: bool = False

    def emit(self, text: object) -> None:
        self.lines.append(str(text))

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        word = "PASS" if ok else "FAIL"
        suffix = f" {detail}" if detail else ""
        self.emit(f"{word} {name}{suffix}")
        if not ok:
            self.failed = True
        return ok


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def redact_exchange_text(text: str) -> str:
    """Hide 0x-hex values and long digit runs in exchange text."""
    if not isinstance(text, str):
        return ""
    hidden = _OX_HEX.sub("<redacted>", text)
    return _LONG_DIGITS.sub("<redacted>", hidden)


def client_id_prefix(client_id: str) -> str:
    return client_id[:8]


def new_client_id(request_id: UUID, leg_id: UUID, attempt: int = 0) -> str:
    return derive_client_order_id(request_id, leg_id, attempt)


def choose_limit_price(mid: Decimal, sz_decimals: int, fraction: Decimal) -> Decimal:
    """Far-from-market buy price, rounded down with the adapter helpers."""
    if not isinstance(mid, Decimal) or not mid.is_finite() or mid <= 0:
        raise ValueError("mid price is invalid")
    price = round_price(mid * fraction, sz_decimals, PriceDirection.DOWN)
    if not is_valid_price(price, sz_decimals):
        raise ValueError("limit price is invalid")
    return price


def choose_size(price: Decimal, sz_decimals: int, target: Decimal = _TARGET_NOTIONAL) -> Decimal:
    """Size whose notional at this price is about the target, rounded up to the lot."""
    if not isinstance(price, Decimal) or not price.is_finite() or price <= 0:
        raise ValueError("price is invalid")
    if isinstance(sz_decimals, bool) or not isinstance(sz_decimals, int) or sz_decimals < 0:
        raise ValueError("sz_decimals is invalid")
    if not isinstance(target, Decimal) or target <= 0:
        raise ValueError("target notional is invalid")
    step = Decimal(1).scaleb(-sz_decimals)
    raw = target / price
    units = (raw / step).to_integral_value(rounding=ROUND_UP)
    size = units * step
    if size <= 0:
        size = step
    if not is_valid_size(size, sz_decimals):
        raise ValueError("size is invalid")
    if size * price < _MIN_NOTIONAL:
        raise ValueError("notional is below the minimum")
    return size


def choose_stage7_size(price: Decimal, sz_decimals: int) -> Decimal:
    """Even step count near 24 USD, so half is on the step and still about 12 USD."""
    size = choose_size(price, sz_decimals, _STAGE7_NOTIONAL)
    step = Decimal(1).scaleb(-sz_decimals)
    units = size / step
    if units != units.to_integral_value():
        raise ValueError("size is invalid")
    if int(units) % 2 != 0:
        size = size + step
    half = size / 2
    while half * price < _STAGE7_HALF_NOTIONAL:
        size = size + (step * 2)
        half = size / 2
    if not is_valid_size(size, sz_decimals) or not is_valid_size(half, sz_decimals):
        raise ValueError("size is invalid")
    return size


def stage4_notional(equity: Decimal) -> Decimal:
    sized = equity * _STAGE4_EQUITY_MULT
    if sized < _STAGE4_MIN_NOTIONAL:
        return _STAGE4_MIN_NOTIONAL
    return sized


def require_allowed(url: str) -> None:
    if url not in ALLOWED_URLS:
        raise SystemExit("refusing to run against a URL that is not allowlisted")
    lowered = url.lower()
    if any(marker in lowered for marker in MAINNET_MARKERS) and "testnet" not in lowered:
        raise SystemExit("refusing to run against a URL that is not allowlisted")


def require_testnet_network(network: HyperliquidNetwork) -> None:
    if network is not HyperliquidNetwork.TESTNET:
        raise SystemExit("refusing to run against a network that is not testnet")
    require_allowed(INFO_URLS[network])
    require_allowed(TESTNET_EXCHANGE_URL)


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(add_help=True)
    parser.add_argument("--run", action="store_true")
    parser.add_argument("--allow-orders", action="store_true")
    parser.add_argument("--stage", type=int, choices=(1, 2, 3, 4, 5, 6, 7))
    parser.add_argument("--include-website-order", action="store_true")
    return parser.parse_args(argv[1:])


def print_plan(output: Output) -> None:
    """Describe every stage. Prices and sizes cannot be known offline."""
    output("Hyperliquid adapter live testnet check")
    output("dry run, nothing sent")
    output("testnet only; mainnet is refused")
    output("nothing is sent unless --run is given")
    output("exactly one stage runs per invocation: --stage 1|2|3|4|5|6|7")
    output("stage 1 needs --run only")
    output("stages 2, 3, 4, 5, 6 and 7 also need --allow-orders")
    output("stage 1 read-only sends: clock probe, validate_credentials, list_instruments,")
    output("  balances, positions, open orders, recent fills, raw userFillsByTime, account mode")
    output("stage 1 places no order")
    output("stage 2 sends: BTC mid read, one BUY GTC limit at mid x 0.80, size about 12 USD")
    output("  at that price, lookup by client id, open orders, repeat place with the same id,")
    output("  cancel, lookup, open orders")
    output("stage 2 prices and sizes are computed from the live mid and BTC rules at run time")
    output("stage 2 refuses to start if any open order already exists")
    output("stage 3 refuses to start if any BTC position or any open order exists")
    output("stage 3 sends: one BUY MARKET about 12 USD notional with max_slippage_bps 100,")
    output("  fills, raw userFillsByTime, then one SELL MARKET reduce_only of the filled size")
    output("stage 3 prices and sizes are computed from the live mid and BTC rules at run time")
    output("stage 4a sends: one BUY GTC limit at mid x 0.50 with notional 200 times equity,")
    output("  never below 100000 USD, expected to be rejected for margin")
    output("stage 4b sends: one small far-from-market BUY GTC limit signed with a throwaway key")
    output("stage 4 prices and sizes are computed from the live mid, equity and BTC rules")
    output("stage 5 refuses to start unless BTC leverage is cross and there is no open order")
    output("  and no BTC position")
    output("stage 5 sends: set BTC cross leverage to 5, read it back, restore the starting")
    output("  leverage, and read it back")
    output("stage 5 restores the starting leverage even if the change or confirm failed")
    output("stage 6 needs --run --allow-orders --stage 6")
    output("stage 6 optional flag --include-website-order")
    output("  without the flag, stage 6 refuses unless there are zero open orders")
    output("  with the flag, stage 6 expects exactly one open website order with no Pluri client id")
    output("  place that website order by hand on the testnet website just before the run")
    output("stage 6 cancel_all cancels EVERY open order on the account")
    output("stage 6 sends: two BTC BUY GTC limits at mid x 0.80 and mid x 0.79, size about 12 USD")
    output("  each, then cancel_all once, then a read-only cancel_all on the empty account")
    output("stage 6 prices and sizes are computed from the live mid and BTC rules at run time")
    output("stage 7 refuses to start if any BTC position or any open order exists")
    output("stage 7 sends: one BUY MARKET on BTC about 24 USD notional with max_slippage_bps 100,")
    output("  size an even number of steps so half stays on the size step, then close_position")
    output("  of half the venue size, then close_position of the rest, then a same-id replay")
    output("stage 7 also calls close_position with max_slippage_bps None and on a flat account;")
    output("  those two refusals must send nothing")
    output("stage 7 never touches an existing ETH position")
    output("stage 7 prices and sizes are computed from the live mid and BTC rules at run time")
    output("computed prices and sizes cannot be known offline")


def _load_settings(output: Output) -> HyperliquidTestnetSecrets:
    try:
        return HyperliquidTestnetSecrets()
    except (ValidationError, Exception):
        output("ERROR")
        raise SystemExit(1) from None


def _btc_instrument(instruments: list[Instrument]) -> Instrument:
    for item in instruments:
        if item.venue_symbol == "BTC":
            return item
    raise SystemExit("BTC is not in the universe")


def _btc_sz_decimals(raw_meta: object) -> int:
    if not isinstance(raw_meta, dict):
        raise SystemExit("BTC is not in the universe")
    for item in parse_universe(raw_meta):
        if item.instrument.venue_symbol == "BTC":
            return item.sz_decimals
    raise SystemExit("BTC is not in the universe")


def _mid_from_raw(raw: object) -> Decimal:
    if not isinstance(raw, dict) or "BTC" not in raw:
        raise SystemExit("BTC mid price is missing")
    try:
        mid = Decimal(str(raw["BTC"]))
    except Exception:
        raise SystemExit("BTC mid price is missing") from None
    if not mid.is_finite() or mid <= 0:
        raise SystemExit("BTC mid price is missing")
    return mid


def _intent(
    instrument: Instrument,
    client_id: str,
    *,
    side: OrderSide,
    order_type: OrderType,
    quantity: Decimal,
    limit_price: Decimal | None,
    time_in_force: TimeInForce,
    reduce_only: bool = False,
    max_slippage_bps: int | None = None,
) -> OrderIntent:
    return OrderIntent.model_validate(
        {
            "client_order_id": client_id,
            "instrument": instrument,
            "order_side": side,
            "order_type": order_type,
            "quantity": quantity,
            "limit_price": limit_price,
            "time_in_force": time_in_force,
            "reduce_only": reduce_only,
            "leverage": None,
            "max_slippage_bps": max_slippage_bps,
        }
    )


def _session(account_ref: str, secret: SecretStr) -> AdapterSession:
    return AdapterSession(
        account_ref=account_ref,
        exchange_code="hyperliquid",
        environment=ExchangeEnvironment.TESTNET,
        secrets={AGENT_SECRET_NAME: secret},
    )


async def build_live_runtime(settings: HyperliquidTestnetSecrets) -> CheckRuntime:
    require_testnet_network(HyperliquidNetwork.TESTNET)
    clock = now_ms
    http = httpx.AsyncClient(timeout=10.0, follow_redirects=False)
    info = HyperliquidInfoClient(HyperliquidNetwork.TESTNET, http)
    exchange = HyperliquidExchangeClient(HyperliquidNetwork.TESTNET)

    async def probe() -> object:
        return await probe_exchange_clock(http, clock, HyperliquidNetwork.TESTNET)

    guard = ClockSkewGuard(probe, clock)
    adapter = HyperliquidAdapter(
        HyperliquidNetwork.TESTNET,
        settings.hl_testnet_master_address,
        info,
        exchange_client=exchange,
        nonce_manager=NonceManager(clock=clock),
        skew_guard=guard,
        ms_clock=clock,
    )
    session = _session("testnet-live-check", settings.hl_testnet_agent_private_key)

    async def close() -> None:
        await adapter.aclose()
        await exchange.aclose()
        await http.aclose()

    agent = Account.from_key(settings.hl_testnet_agent_private_key.get_secret_value()).address
    return CheckRuntime(
        adapter=adapter,
        session=session,
        info=info,
        master=settings.hl_testnet_master_address,
        probe=probe,
        close=close,
        simulated=False,
        agent_address=agent,
        ms_clock=clock,
        sleep=asyncio.sleep,
    )


async def _probe_or_stop(runtime: CheckRuntime, log: CheckLog) -> int | None:
    try:
        reading = await runtime.probe()
    except (ClockProbeError, TradingError, Exception):
        log.emit("FAIL clock probe")
        log.emit("clock probe failed; nothing sent")
        log.failed = True
        return None
    offset = getattr(reading, "offset_ms", None)
    if not isinstance(offset, int) or isinstance(offset, bool):
        log.emit("FAIL clock probe")
        log.failed = True
        return None
    return offset


def _days_left(agents_raw: object, agent_address: str, now: datetime) -> int | None:
    try:
        agents = parse_extra_agents(agents_raw)
    except Exception:
        return None
    match = next(
        (item for item in agents if item.address.lower() == agent_address.lower()),
        None,
    )
    if match is None:
        return None
    seconds = agent_seconds_left(match, now)
    if seconds < 0:
        return 0
    return seconds // _DAY_SECONDS


def definitely_not_placed(error: BaseException) -> bool:
    """True when a place_order error means the venue never received a live order."""
    return isinstance(
        error, (ExchangeRejected, ValidationFailed, ExchangeDown, InsufficientMargin, AuthFailed)
    )


def stage4_counts_as_rejected(error: BaseException) -> bool:
    return isinstance(error, (ExchangeRejected, InsufficientMargin, AuthFailed))


async def _pause(runtime: CheckRuntime) -> None:
    if runtime.pause is not None:
        await runtime.pause()
        return
    await asyncio.sleep(1)


def _manual_unclear(log: CheckLog, client_id: str) -> None:
    log.emit(
        "MANUAL CHECK NEEDED: an order may exist (client id prefix "
        f"{client_id_prefix(client_id)})"
    )
    log.failed = True


def _fill_rows(raw: object) -> list[dict[str, object]]:
    if not isinstance(raw, list):
        return []
    return [row for row in raw if isinstance(row, dict)]


def _cloid_count(rows: list[dict[str, object]]) -> int:
    return sum(1 for row in rows if "cloid" in row)


def _btc_positions(positions: list[object]) -> list[object]:
    found: list[object] = []
    for item in positions:
        instrument = getattr(item, "instrument", None)
        symbol = getattr(instrument, "venue_symbol", None)
        if symbol == "BTC":
            found.append(item)
    return found


async def _raw_fills(runtime: CheckRuntime, start_ms: int) -> list[dict[str, object]]:
    raw = await runtime.info.post_info(
        "userFillsByTime",
        user=runtime.master,
        startTime=start_ms,
    )
    return _fill_rows(raw)


async def run_stage1(runtime: CheckRuntime, log: CheckLog) -> None:
    offset = await _probe_or_stop(runtime, log)
    if offset is None:
        return
    log.check("clock probe offset_ms", True, str(offset))
    creds = await runtime.adapter.validate_credentials(runtime.session)
    agents_raw = await runtime.info.post_info("extraAgents", user=runtime.master)
    days = _days_left(agents_raw, runtime.agent_address, datetime.now(UTC))
    log.check("validate_credentials ok", creds.ok is True, "yes" if creds.ok else "no")
    days_text = str(days) if days is not None else "unknown"
    log.check("validate_credentials days left", days is not None, days_text)
    instruments = await runtime.adapter.list_instruments(runtime.session)
    listed = any(item.venue_symbol == "BTC" for item in instruments)
    log.check("list_instruments contains BTC", listed)
    balances = await runtime.adapter.get_balances(runtime.session)
    equity = balances[0].equity if balances else Decimal("0")
    rounded = int(equity.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    log.check("balances equity whole USD", True, str(rounded))
    positions = await runtime.adapter.get_positions(runtime.session)
    open_orders = await runtime.adapter.get_open_orders(runtime.session)
    log.check("positions count", True, str(len(positions)))
    log.check("open orders count", True, str(len(open_orders)))
    since = datetime.now(UTC) - _FILL_LOOKBACK
    fills = await runtime.adapter.get_fills(runtime.session, since)
    start_ms = int(since.timestamp() * 1000)
    raw_rows = await _raw_fills(runtime, start_ms)
    log.check("recent fills count", True, str(len(fills)))
    log.check("raw fills with cloid key", True, str(_cloid_count(raw_rows)))
    mode_raw = await runtime.info.post_info("userAbstraction", user=runtime.master)
    try:
        unified = parse_account_abstraction(mode_raw) is AccountMode.UNIFIED
    except Exception:
        unified = False
    log.check("account mode unified", unified)
    await _probe_active_asset(runtime, log, "BTC")
    await _probe_active_asset(runtime, log, "ETH")
    await _probe_position_leverage(runtime, log)


def _sorted_keys(value: object) -> str:
    if not isinstance(value, dict):
        raise ValueError("reply is not an object")
    return ",".join(sorted(str(key) for key in value))


def _leverage_fields(raw: object) -> tuple[str, str]:
    if not isinstance(raw, dict):
        raise ValueError("leverage is not an object")
    kind = raw.get("type")
    amount = raw.get("value")
    if not isinstance(kind, str) or kind == "":
        raise ValueError("leverage type is not a string")
    if isinstance(amount, bool) or not isinstance(amount, (int, float)):
        raise ValueError("leverage value is not a number")
    return kind, str(amount)


async def _probe_active_asset(runtime: CheckRuntime, log: CheckLog, coin: str) -> None:
    """Read-only activeAssetData probe. VERIFY: not confirmed on the official docs."""
    label = f"activeAssetData {coin}"
    try:
        raw = await runtime.info.post_info(
            "activeAssetData",
            user=runtime.master,
            coin=coin,
        )
        keys = _sorted_keys(raw)
        if not isinstance(raw, dict):
            raise ValueError("reply is not an object")
        kind, amount = _leverage_fields(raw.get("leverage"))
        max_sizes = raw.get("maxTradeSzs")
        available = raw.get("availableToTrade")
        if not isinstance(max_sizes, list) or not isinstance(available, list):
            raise ValueError("trade size lists are missing")
        log.check(f"{label} keys", True, keys)
        log.check(f"{label} leverage type", True, kind)
        log.check(f"{label} leverage value", True, amount)
        log.check(f"{label} maxTradeSzs length", True, str(len(max_sizes)))
        log.check(f"{label} availableToTrade length", True, str(len(available)))
        present = "yes" if "markPx" in raw else "no"
        log.check(f"{label} markPx present", True, present)
    except Exception as error:
        log.check(label, False, type(error).__name__)


async def _probe_position_leverage(runtime: CheckRuntime, log: CheckLog) -> None:
    """Read-only clearinghouse leverage probe. Prints no sizes, prices, margin or PnL."""
    try:
        raw = await runtime.info.post_info("clearinghouseState", user=runtime.master)
        if not isinstance(raw, dict):
            raise ValueError("clearinghouse reply is not an object")
        rows = raw.get("assetPositions")
        if not isinstance(rows, list):
            raise ValueError("assetPositions is not a list")
        log.check("clearinghouseState positions", True, str(len(rows)))
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("position row is not an object")
            position = row.get("position")
            keys = _sorted_keys(position)
            if not isinstance(position, dict):
                raise ValueError("position is not an object")
            coin = position.get("coin")
            if not isinstance(coin, str) or coin == "":
                raise ValueError("position coin is missing")
            kind, amount = _leverage_fields(position.get("leverage"))
            log.check(f"position {coin} keys", True, keys)
            log.check(f"position {coin} leverage type", True, kind)
            log.check(f"position {coin} leverage value", True, amount)
    except Exception as error:
        log.check("clearinghouseState leverage", False, type(error).__name__)


async def _cancel_once(
    runtime: CheckRuntime,
    instrument: Instrument,
    client_id: str,
    log: CheckLog,
) -> None:
    try:
        await runtime.adapter.cancel_order(runtime.session, instrument, client_id)
    except Exception:
        log.emit("MANUAL CHECK NEEDED: an order may still be open")
        log.failed = True
        return
    log.emit("cleanup cancel sent")


async def run_stage2(
    runtime: CheckRuntime,
    log: CheckLog,
    request_id: UUID,
) -> None:
    if await _probe_or_stop(runtime, log) is None:
        return
    instruments = await runtime.adapter.list_instruments(runtime.session)
    instrument = _btc_instrument(instruments)
    existing = await runtime.adapter.get_open_orders(runtime.session)
    if existing:
        log.check("stage 2 refuses existing open order", False)
        log.emit("stage 2 refused: an open order already exists")
        return
    log.check("stage 2 refuses existing open order", True, "clear")
    meta = await runtime.info.post_info("meta")
    sz_decimals = _btc_sz_decimals(meta)
    mid = _mid_from_raw(await runtime.info.post_info("allMids"))
    price = choose_limit_price(mid, sz_decimals, _STAGE2_FRACTION)
    size = choose_size(price, sz_decimals)
    client_id = new_client_id(request_id, _LEG_STAGE2)
    log.emit(f"client id prefix {client_id_prefix(client_id)}")
    intent = _intent(
        instrument,
        client_id,
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        quantity=size,
        limit_price=price,
        time_in_force=TimeInForce.GTC,
    )
    placed: ExchangeOrder | None = None
    cancelled = False
    try:
        try:
            placed = await runtime.adapter.place_order(runtime.session, intent)
        except Exception as error:
            if definitely_not_placed(error):
                log.emit("FAIL stage 2")
                log.failed = True
            else:
                _manual_unclear(log, client_id)
            return
        log.check("place_order status OPEN", placed.status is OrderStatus.OPEN, placed.status.value)
        found = await runtime.adapter.get_order_by_client_id(
            runtime.session, instrument, client_id
        )
        log.check("get_order_by_client_id finds it", found is not None)
        open_orders = await runtime.adapter.get_open_orders(runtime.session)
        match = next((item for item in open_orders if item.client_order_id == client_id), None)
        log.check("get_open_orders contains it", match is not None)
        surfaced = match is not None and match.client_order_id == client_id
        log.check("open order client_order_id equals sent id", surfaced)
        before = len(open_orders)
        again = await runtime.adapter.place_order(runtime.session, intent)
        after_orders = await runtime.adapter.get_open_orders(runtime.session)
        same = (
            placed.exchange_order_id is not None
            and again.exchange_order_id == placed.exchange_order_id
        )
        ours = [item for item in after_orders if item.client_order_id == client_id]
        log.check("repeat place returns the same order", same)
        log.check("open order count stays 1", before == 1 and len(after_orders) == 1)
        log.check("repeat place did not add a second open order", len(ours) == 1)
        cancel_result = await runtime.adapter.cancel_order(runtime.session, instrument, client_id)
        cancelled = True
        log.check(
            "cancel_order result CANCELLED",
            cancel_result.status is OrderStatus.CANCELLED,
            cancel_result.status.value,
        )
        terminal = await runtime.adapter.get_order_by_client_id(
            runtime.session, instrument, client_id
        )
        log.check(
            "lookup after cancel is terminal",
            terminal is not None and terminal.status in _TERMINAL,
            terminal.status.value if terminal is not None else "missing",
        )
        leftover = await runtime.adapter.get_open_orders(runtime.session)
        log.check("get_open_orders is empty", leftover == [])
    except Exception:
        if placed is not None and not cancelled:
            await _cancel_once(runtime, instrument, client_id, log)
        raise


async def run_stage3(
    runtime: CheckRuntime,
    log: CheckLog,
    request_id: UUID,
) -> None:
    if await _probe_or_stop(runtime, log) is None:
        return
    instruments = await runtime.adapter.list_instruments(runtime.session)
    instrument = _btc_instrument(instruments)
    positions = await runtime.adapter.get_positions(runtime.session)
    open_orders = await runtime.adapter.get_open_orders(runtime.session)
    if _btc_positions(positions) or open_orders:
        log.check("stage 3 refuses existing position or open order", False)
        log.emit("stage 3 refused: a BTC position or an open order already exists")
        return
    log.check("stage 3 refuses existing position or open order", True, "clear")
    meta = await runtime.info.post_info("meta")
    sz_decimals = _btc_sz_decimals(meta)
    mid = _mid_from_raw(await runtime.info.post_info("allMids"))
    size = choose_size(mid, sz_decimals)
    buy_id = new_client_id(request_id, _LEG_STAGE3_BUY)
    log.emit(f"client id prefix {client_id_prefix(buy_id)}")
    since = datetime.now(UTC) - timedelta(minutes=5)
    start_ms = int(since.timestamp() * 1000)
    before_fills = await runtime.adapter.get_fills(runtime.session, since)
    before_ids = {fill.exchange_trade_id for fill in before_fills}
    before_raw = await _raw_fills(runtime, start_ms)
    before_tids = {row.get("tid") for row in before_raw}
    buy = _intent(
        instrument,
        buy_id,
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        quantity=size,
        limit_price=None,
        time_in_force=TimeInForce.IOC,
        max_slippage_bps=100,
    )
    placed: ExchangeOrder | None = None
    filled_size = Decimal("0")
    buy_unclear = False
    try:
        try:
            placed = await runtime.adapter.place_order(runtime.session, buy)
        except Exception as error:
            if definitely_not_placed(error):
                log.emit("FAIL stage 3 buy")
                log.failed = True
            else:
                _manual_unclear(log, buy_id)
                buy_unclear = True
        if placed is not None:
            accepted = placed.status is OrderStatus.FILLED or (
                placed.status is OrderStatus.CANCELLED and placed.raw_status == "filled_partial"
            )
            log.check(
                "market buy FILLED or CANCELLED filled_partial",
                accepted,
                placed.status.value,
            )
            filled_size = placed.filled_quantity
            after_fills = await runtime.adapter.get_fills(runtime.session, since)
            new_fills = [fill for fill in after_fills if fill.exchange_trade_id not in before_ids]
            after_raw = await _raw_fills(runtime, start_ms)
            new_rows = [row for row in after_raw if row.get("tid") not in before_tids]
            reads = 1
            while not new_fills and reads < 3:
                await _pause(runtime)
                after_fills = await runtime.adapter.get_fills(runtime.session, since)
                new_fills = [
                    fill for fill in after_fills if fill.exchange_trade_id not in before_ids
                ]
                after_raw = await _raw_fills(runtime, start_ms)
                new_rows = [row for row in after_raw if row.get("tid") not in before_tids]
                reads += 1
            log.check("new adapter fill exists", bool(new_fills), "yes" if new_fills else "no")
            equals_client = bool(new_fills) and all(
                fill.client_order_id == buy_id for fill in new_fills
            )
            log.check(
                "adapter fill client_order_id equals our id",
                equals_client,
                "true" if equals_client else "false",
            )
            has_cloid = bool(new_rows) and any("cloid" in row for row in new_rows)
            log.check(
                "raw new fill has cloid key",
                True,
                "true" if has_cloid else "false",
            )
            expected = "0x" + buy_id
            equals = bool(new_rows) and any(row.get("cloid") == expected for row in new_rows)
            log.check(
                "raw new fill cloid equals our id",
                True,
                "true" if equals else "false",
            )
    finally:
        await _flatten_stage3(
            runtime, log, request_id, instrument, filled_size, buy_unclear=buy_unclear
        )


async def _flatten_place(
    runtime: CheckRuntime,
    log: CheckLog,
    intent: OrderIntent,
    client_id: str,
) -> None:
    try:
        await runtime.adapter.place_order(runtime.session, intent)
    except Exception as error:
        if definitely_not_placed(error):
            log.emit("FAIL stage 3 flatten")
            log.failed = True
        else:
            _manual_unclear(log, client_id)


async def _flatten_stage3(
    runtime: CheckRuntime,
    log: CheckLog,
    request_id: UUID,
    instrument: Instrument,
    filled_size: Decimal,
    *,
    buy_unclear: bool = False,
) -> None:
    positions = await runtime.adapter.get_positions(runtime.session)
    btc = _btc_positions(positions)
    size = filled_size
    if btc:
        size = getattr(btc[0], "size", filled_size)
    if size <= 0 and not btc:
        log.emit("final position size 0")
        if not buy_unclear:
            log.check("final position size", True, "0")
        return
    sell_id = new_client_id(request_id, _LEG_STAGE3_SELL)
    log.emit(f"client id prefix {client_id_prefix(sell_id)}")
    sell = _intent(
        instrument,
        sell_id,
        side=OrderSide.SELL,
        order_type=OrderType.MARKET,
        quantity=size if size > 0 else filled_size,
        limit_price=None,
        time_in_force=TimeInForce.IOC,
        reduce_only=True,
        max_slippage_bps=100,
    )
    await _flatten_place(runtime, log, sell, sell_id)
    leftover = _btc_positions(await runtime.adapter.get_positions(runtime.session))
    final = getattr(leftover[0], "size", Decimal("0")) if leftover else Decimal("0")
    log.emit(f"final position size {final}")
    if buy_unclear:
        return
    if final == 0:
        log.check("final position size", True, "0")
        return
    retry_id = new_client_id(request_id, _LEG_STAGE3_FLATTEN)
    retry = _intent(
        instrument,
        retry_id,
        side=OrderSide.SELL,
        order_type=OrderType.MARKET,
        quantity=final,
        limit_price=None,
        time_in_force=TimeInForce.IOC,
        reduce_only=True,
        max_slippage_bps=100,
    )
    await _flatten_place(runtime, log, retry, retry_id)
    leftover = _btc_positions(await runtime.adapter.get_positions(runtime.session))
    final = getattr(leftover[0], "size", Decimal("0")) if leftover else Decimal("0")
    log.emit(f"final position size {final}")
    if final != 0:
        log.emit("MANUAL CHECK NEEDED")
        log.failed = True
        log.check("final position size", False, str(final))
    else:
        log.check("final position size", True, "0")


def _print_rejection(log: CheckLog, label: str, error: BaseException) -> None:
    log.emit(f"{label} exception {type(error).__name__}")
    if not isinstance(error, TradingError):
        return
    message = redact_exchange_text(error.message)
    log.emit(f"{label} message {message}")
    if isinstance(error, ExchangeRejected):
        log.emit(f"{label} exchange_text {redact_exchange_text(error.exchange_text)}")
        log.emit(f"{label} exchange_code {redact_exchange_text(error.exchange_code)}")


def _handle_stage4_place_error(
    log: CheckLog,
    label: str,
    client_id: str,
    error: BaseException,
) -> None:
    _print_rejection(log, label, error)
    if stage4_counts_as_rejected(error):
        log.check(f"{label} rejected", True)
        return
    log.check(f"{label} rejected", False)
    if not isinstance(error, ValidationFailed):
        _manual_unclear(log, client_id)


async def run_stage4(
    runtime: CheckRuntime,
    log: CheckLog,
    request_id: UUID,
) -> None:
    if await _probe_or_stop(runtime, log) is None:
        return
    instruments = await runtime.adapter.list_instruments(runtime.session)
    instrument = _btc_instrument(instruments)
    meta = await runtime.info.post_info("meta")
    sz_decimals = _btc_sz_decimals(meta)
    mid = _mid_from_raw(await runtime.info.post_info("allMids"))
    balances = await runtime.adapter.get_balances(runtime.session)
    equity = balances[0].equity if balances else Decimal("0")
    price = choose_limit_price(mid, sz_decimals, _STAGE4_FRACTION)
    size = choose_size(price, sz_decimals, stage4_notional(equity))
    margin_id = new_client_id(request_id, _LEG_STAGE4_MARGIN)
    log.emit(f"client id prefix {client_id_prefix(margin_id)}")
    intent = _intent(
        instrument,
        margin_id,
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        quantity=size,
        limit_price=price,
        time_in_force=TimeInForce.GTC,
    )
    try:
        placed = await runtime.adapter.place_order(runtime.session, intent)
        if placed.status is OrderStatus.OPEN:
            log.emit("stage 4a unexpectedly accepted and OPEN; cancelling at once")
            try:
                await runtime.adapter.cancel_order(runtime.session, instrument, margin_id)
                log.emit("stage 4a cancel sent")
            except Exception:
                log.emit("MANUAL CHECK NEEDED: an order may still be open")
            log.failed = True
        else:
            log.emit(f"stage 4a unexpected status {placed.status.value}")
            log.failed = True
    except Exception as error:
        _handle_stage4_place_error(log, "stage 4a", margin_id, error)

    small_price = choose_limit_price(mid, sz_decimals, _STAGE2_FRACTION)
    small_size = choose_size(small_price, sz_decimals)
    throwaway = Account.create()
    key_hex = throwaway.key.hex()
    if not key_hex.startswith("0x"):
        key_hex = "0x" + key_hex
    throwaway_session = _session("testnet-live-check", SecretStr(key_hex))
    agent_id = new_client_id(request_id, _LEG_STAGE4_AGENT)
    log.emit(f"client id prefix {client_id_prefix(agent_id)}")
    agent_intent = _intent(
        instrument,
        agent_id,
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        quantity=small_size,
        limit_price=small_price,
        time_in_force=TimeInForce.GTC,
    )
    try:
        placed = await runtime.adapter.place_order(throwaway_session, agent_intent)
        log.emit(f"stage 4b unexpected status {placed.status.value}")
        if placed.status is OrderStatus.OPEN:
            try:
                await runtime.adapter.cancel_order(
                    throwaway_session, instrument, agent_id
                )
            except Exception:
                log.emit("MANUAL CHECK NEEDED: an order may still be open")
        log.failed = True
    except Exception as error:
        _handle_stage4_place_error(log, "stage 4b", agent_id, error)


async def _read_btc_leverage(runtime: CheckRuntime) -> ActiveAssetLeverage:
    """Read BTC leverage with the adapter's activeAssetData parser."""
    raw = await runtime.info.post_info(
        "activeAssetData",
        user=runtime.master,
        coin="BTC",
    )
    return parse_active_asset_data(raw, "BTC")


def _print_first_update_leverage(log: CheckLog, error: BaseException | None) -> None:
    if error is None:
        log.emit("updateLeverage reply ok")
        return
    log.emit(type(error).__name__)
    if isinstance(error, ExchangeRejected):
        log.emit(f"exchange_code {redact_exchange_text(error.exchange_code)}")
        log.emit(f"exchange_text {redact_exchange_text(error.exchange_text)}")


def _leverage_is(parsed: ActiveAssetLeverage, mode: LeverageType, value: int) -> bool:
    return parsed.leverage_mode is mode and parsed.leverage_value == value


def _runtime_now(runtime: CheckRuntime) -> int:
    clock = now_ms if runtime.ms_clock is None else runtime.ms_clock
    return clock()


async def _runtime_sleep(runtime: CheckRuntime, seconds: float) -> None:
    sleeper = asyncio.sleep if runtime.sleep is None else runtime.sleep
    await sleeper(seconds)


async def _wait_until_conclusive(
    runtime: CheckRuntime,
    log: CheckLog,
    conclusive_after_ms: int | None,
) -> None:
    log.emit("waiting for the unclear send to become conclusive")
    if isinstance(conclusive_after_ms, bool) or not isinstance(conclusive_after_ms, int):
        return
    for _ in range(40):
        now = _runtime_now(runtime)
        if now >= conclusive_after_ms:
            return
        remaining_ms = conclusive_after_ms - now
        await _runtime_sleep(runtime, remaining_ms / 1000)


def _stage5_target(starting: int) -> int:
    if starting == _STAGE5_TARGET:
        return 4
    return _STAGE5_TARGET


async def _send_restore_once(
    runtime: CheckRuntime,
    log: CheckLog,
    instrument: Instrument,
    starting: int,
) -> bool:
    """Send the restore once. Return True when the send failed."""
    try:
        await runtime.adapter.set_leverage(
            runtime.session,
            instrument,
            starting,
            MarginMode.CROSS,
        )
        return False
    except Exception as error:
        if isinstance(error, ExchangeRejected):
            log.emit(type(error).__name__)
            log.emit(f"exchange_code {redact_exchange_text(error.exchange_code)}")
            log.emit(f"exchange_text {redact_exchange_text(error.exchange_text)}")
        elif isinstance(error, UnknownOutcome):
            log.emit(type(error).__name__)
        else:
            log.emit(f"FAIL unexpected {type(error).__name__}")
        log.emit("MANUAL CHECK NEEDED (BTC leverage may still be at the test value)")
        log.failed = True
        return True


async def _restore_btc_leverage(
    runtime: CheckRuntime,
    log: CheckLog,
    instrument: Instrument,
    starting: int,
    unclear: UnknownOutcome | None,
) -> None:
    """Put BTC leverage back. Never retry a send."""
    log.emit("stage 5 restore")
    if unclear is not None:
        await _wait_until_conclusive(runtime, log, unclear.conclusive_after_ms)
    try:
        parsed = await _read_btc_leverage(runtime)
    except Exception as error:
        log.emit(f"FAIL unexpected {type(error).__name__}")
        log.check("BTC leverage restored", False)
        parsed = None
    if parsed is not None and _leverage_is(parsed, LeverageType.CROSS, starting):
        if unclear is not None:
            log.check("BTC leverage restored", True, str(parsed.leverage_value))
        else:
            log.emit("BTC leverage already at start")
        return
    send_failed = await _send_restore_once(runtime, log, instrument, starting)
    try:
        after = await _read_btc_leverage(runtime)
    except Exception as error:
        log.emit(f"FAIL unexpected {type(error).__name__}")
        log.check("BTC leverage restored", False)
        return
    restored = _leverage_is(after, LeverageType.CROSS, starting)
    if send_failed:
        log.check("BTC leverage restored", False, str(after.leverage_value))
        return
    log.check("BTC leverage restored", restored, str(after.leverage_value))


async def run_stage5(runtime: CheckRuntime, log: CheckLog) -> None:
    if await _probe_or_stop(runtime, log) is None:
        return
    instruments = await runtime.adapter.list_instruments(runtime.session)
    instrument = _btc_instrument(instruments)
    try:
        start = await _read_btc_leverage(runtime)
    except Exception as error:
        log.emit(f"FAIL unexpected {type(error).__name__}")
        log.failed = True
        return
    if start.leverage_mode is not LeverageType.CROSS:
        log.check("BTC leverage type is cross", False, start.leverage_mode.value)
        log.emit("stage 5 refused: BTC leverage is not cross")
        return
    log.check("BTC leverage type is cross", True, "cross")
    starting = start.leverage_value
    target = _stage5_target(starting)
    log.emit(f"BTC starting leverage {starting}")
    log.emit(f"BTC test leverage {target}")
    positions = await runtime.adapter.get_positions(runtime.session)
    open_orders = await runtime.adapter.get_open_orders(runtime.session)
    if _btc_positions(positions) or open_orders:
        log.check("stage 5 refuses existing position or open order", False)
        log.emit("stage 5 refused: a BTC position or an open order already exists")
        return
    log.check("stage 5 refuses existing position or open order", True, "clear")
    unclear: UnknownOutcome | None = None
    try:
        try:
            await runtime.adapter.set_leverage(
                runtime.session,
                instrument,
                target,
                MarginMode.CROSS,
            )
            _print_first_update_leverage(log, None)
            log.check(f"set BTC leverage to {target}", True)
        except UnknownOutcome as error:
            unclear = error
            _print_first_update_leverage(log, error)
            log.emit("MANUAL CHECK NEEDED (BTC leverage may have changed)")
            log.failed = True
        except ExchangeRejected as error:
            _print_first_update_leverage(log, error)
            log.check(f"set BTC leverage to {target}", False)
        except Exception as error:
            log.emit(f"FAIL unexpected {type(error).__name__}")
            if not isinstance(error, TradingError):
                log.emit("MANUAL CHECK NEEDED (BTC leverage may have changed)")
            log.failed = True
        try:
            current = await _read_btc_leverage(runtime)
            confirmed = _leverage_is(current, LeverageType.CROSS, target)
            detail = f"{current.leverage_mode.value} {current.leverage_value}"
            log.check(f"BTC leverage is cross {target}", confirmed, detail)
        except Exception as error:
            log.emit(f"FAIL unexpected {type(error).__name__}")
            log.failed = True
    finally:
        await _restore_btc_leverage(runtime, log, instrument, starting, unclear)


def _stage6_expected_count(include_website_order: bool) -> int:
    return 3 if include_website_order else 2


def _stage6_precondition(
    log: CheckLog,
    open_orders: list[ExchangeOrder],
    include_website_order: bool,
) -> bool:
    if include_website_order:
        if len(open_orders) != 1:
            log.emit("FAIL stage 6: expected exactly one website order")
            log.failed = True
            return False
        if open_orders[0].client_order_id is not None:
            log.emit("FAIL stage 6: the open order has a Pluri client id")
            log.failed = True
            return False
        return True
    if open_orders:
        log.emit("FAIL stage 6: an open order already exists")
        log.failed = True
        return False
    return True


def _print_cancel_all_result(log: CheckLog, result: CancelAllResult) -> None:
    counts = {outcome: 0 for outcome in CancelOutcome}
    for item in result.items:
        counts[item.outcome] = counts.get(item.outcome, 0) + 1
    log.emit(f"cancel_all CANCELLED {counts[CancelOutcome.CANCELLED]}")
    log.emit(f"cancel_all REJECTED {counts[CancelOutcome.REJECTED]}")
    log.emit(f"cancel_all UNKNOWN {counts[CancelOutcome.UNKNOWN]}")
    log.emit(f"cancel_all NOT_SENT {counts[CancelOutcome.NOT_SENT]}")
    flag = "true" if result.local_unresolved else "false"
    log.emit(f"cancel_all local_unresolved {flag}")
    log.emit(f"cancel_all skipped non-perp orders {result.skipped_unsupported_orders}")
    for item in result.items:
        if item.outcome is CancelOutcome.CANCELLED:
            continue
        reason = redact_exchange_text(item.reason or "")
        if reason:
            log.emit(f"cancel_all item {item.outcome.value} {reason}")
        else:
            log.emit(f"cancel_all item {item.outcome.value}")
    parsed_and_cancelled = bool(result.items) and all(
        item.outcome is CancelOutcome.CANCELLED for item in result.items
    )
    if parsed_and_cancelled:
        log.emit("cancel by order id reply ok")


async def _stage6_cancel_all(
    runtime: CheckRuntime,
    log: CheckLog,
) -> CancelAllResult | None:
    try:
        result = await runtime.adapter.cancel_all(runtime.session, None)
    except Exception as error:
        log.emit(f"FAIL unexpected {type(error).__name__}")
        log.failed = True
        return None
    _print_cancel_all_result(log, result)
    unknown = [item for item in result.items if item.outcome is CancelOutcome.UNKNOWN]
    if unknown:
        log.emit("MANUAL CHECK NEEDED (open orders may remain)")
        log.failed = True
        latest = None
        for item in unknown:
            stamp = item.conclusive_after_ms
            if isinstance(stamp, int) and not isinstance(stamp, bool):
                latest = stamp if latest is None else max(latest, stamp)
        await _wait_until_conclusive(runtime, log, latest)
        try:
            await runtime.adapter.get_open_orders(runtime.session)
        except Exception as error:
            log.emit(f"FAIL unexpected {type(error).__name__}")
            log.failed = True
    return result


async def _stage6_checks(
    runtime: CheckRuntime,
    log: CheckLog,
    result: CancelAllResult | None,
    expected: int,
    include_website_order: bool,
) -> None:
    if result is None:
        log.check("cancel_all item count", False)
        log.check("all items CANCELLED", False)
        return
    log.check("cancel_all item count", len(result.items) == expected, str(len(result.items)))
    all_cancelled = bool(result.items) and all(
        item.outcome is CancelOutcome.CANCELLED for item in result.items
    )
    log.check("all items CANCELLED", all_cancelled)
    if include_website_order:
        website = sum(1 for item in result.items if item.client_order_id is None)
        log.check("exactly one item has client_order_id None", website == 1, str(website))
    skipped = result.skipped_unsupported_orders
    leftover: list[object] = []
    if skipped == 0:
        leftover = await runtime.adapter.get_open_orders(runtime.session)
        log.check("open orders empty after cancel_all", leftover == [], str(len(leftover)))
    else:
        log.check("open orders empty after cancel_all", all_cancelled)
    if leftover:
        log.check("empty cancel_all returns zero items", False)
        if runtime.send_count is None:
            log.check("empty cancel_all returned no items (no send counter live)", False)
        else:
            log.check("empty cancel_all sent nothing", False)
        return
    before = None if runtime.send_count is None else runtime.send_count()
    empty = await runtime.adapter.cancel_all(runtime.session, None)
    log.emit(f"cancel_all skipped non-perp orders {empty.skipped_unsupported_orders}")
    log.check("empty cancel_all returns zero items", empty.items == [])
    if runtime.send_count is None:
        log.check(
            "empty cancel_all returned no items (no send counter live)",
            empty.items == [],
        )
        return
    after = runtime.send_count()
    log.check("empty cancel_all sent nothing", after == before)


async def run_stage6(
    runtime: CheckRuntime,
    log: CheckLog,
    request_id: UUID,
    include_website_order: bool,
) -> None:
    if await _probe_or_stop(runtime, log) is None:
        return
    existing = await runtime.adapter.get_open_orders(runtime.session)
    if not _stage6_precondition(log, existing, include_website_order):
        return
    instruments = await runtime.adapter.list_instruments(runtime.session)
    instrument = _btc_instrument(instruments)
    meta = await runtime.info.post_info("meta")
    sz_decimals = _btc_sz_decimals(meta)
    mid = _mid_from_raw(await runtime.info.post_info("allMids"))
    near_price = choose_limit_price(mid, sz_decimals, _STAGE6_FRACTION_NEAR)
    far_price = choose_limit_price(mid, sz_decimals, _STAGE6_FRACTION_FAR)
    near_size = choose_size(near_price, sz_decimals)
    far_size = choose_size(far_price, sz_decimals)
    orders = (
        (new_client_id(request_id, _LEG_STAGE6_NEAR), near_price, near_size),
        (new_client_id(request_id, _LEG_STAGE6_FAR), far_price, far_size),
    )
    expected = _stage6_expected_count(include_website_order)
    placed_any = False
    step5_ran = False
    result: CancelAllResult | None = None
    try:
        for client_id, price, size in orders:
            intent = _intent(
                instrument,
                client_id,
                side=OrderSide.BUY,
                order_type=OrderType.LIMIT,
                quantity=size,
                limit_price=price,
                time_in_force=TimeInForce.GTC,
            )
            try:
                placed = await runtime.adapter.place_order(runtime.session, intent)
            except Exception as error:
                if definitely_not_placed(error):
                    log.emit("FAIL stage 6 placement")
                    log.failed = True
                else:
                    log.emit("MANUAL CHECK NEEDED: an order may exist")
                    log.failed = True
                    placed_any = True
                break
            placed_any = True
            if placed.status is not OrderStatus.OPEN:
                log.emit("FAIL stage 6 placement")
                log.failed = True
                break
        open_after = await runtime.adapter.get_open_orders(runtime.session)
        log.check(
            "open order count after placement",
            len(open_after) == expected,
            str(len(open_after)),
        )
        result = await _stage6_cancel_all(runtime, log)
        step5_ran = True
        await _stage6_checks(runtime, log, result, expected, include_website_order)
    finally:
        if placed_any and not step5_ran:
            await _stage6_cancel_all(runtime, log)


def _single_btc(positions: list[object]) -> object | None:
    found = _btc_positions(positions)
    if len(found) != 1:
        return None
    return found[0]


def _btc_size(position: object | None) -> Decimal | None:
    if position is None:
        return None
    size = getattr(position, "size", None)
    if not isinstance(size, Decimal):
        return None
    return size


async def _btc_fill_count(runtime: CheckRuntime, instrument: Instrument) -> int:
    since = datetime.now(UTC) - _FILL_LOOKBACK
    fills = await runtime.adapter.get_fills(runtime.session, since)
    return sum(1 for fill in fills if fill.instrument_symbol == instrument.canonical_symbol)


def _print_stage7_close_reject(log: CheckLog, error: ExchangeRejected) -> None:
    log.emit(type(error).__name__)
    log.emit(f"exchange_code {redact_exchange_text(error.exchange_code)}")
    log.emit(f"exchange_text {redact_exchange_text(error.exchange_text)}")


def _stage7_conclusive_after_ms(error: BaseException) -> int | None:
    value = getattr(error, "conclusive_after_ms", None)
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


async def _stage7_unclear(
    runtime: CheckRuntime,
    log: CheckLog,
    error: BaseException,
) -> None:
    log.emit("MANUAL CHECK NEEDED (a BTC position may remain)")
    log.failed = True
    conclusive = _stage7_conclusive_after_ms(error)
    if conclusive is not None:
        await _wait_until_conclusive(runtime, log, conclusive)
    try:
        positions = await runtime.adapter.get_positions(runtime.session)
    except Exception as read_error:
        log.emit(f"FAIL unexpected {type(read_error).__name__}")
        log.failed = True
        return
    if _btc_positions(positions):
        log.emit("BTC position after unclear send: present")
        return
    log.emit("BTC position after unclear send: absent")


async def _stage7_cleanup(
    runtime: CheckRuntime,
    log: CheckLog,
    request_id: UUID,
    instrument: Instrument,
) -> None:
    try:
        positions = await runtime.adapter.get_positions(runtime.session)
    except Exception as error:
        log.emit(f"FAIL unexpected {type(error).__name__}")
        log.failed = True
        return
    if not _btc_positions(positions):
        return
    client_id = new_client_id(request_id, _LEG_STAGE7_CLEANUP)
    try:
        closed = await runtime.adapter.close_position(
            runtime.session,
            instrument,
            None,
            client_id,
            None,
            100,
        )
    except UnknownOutcome as error:
        await _stage7_unclear(runtime, log, error)
        return
    except Exception as error:
        log.emit(f"FAIL unexpected {type(error).__name__}")
        log.failed = True
        return
    log.emit(f"cleanup close status {closed.status.value}")
    try:
        leftover = await runtime.adapter.get_positions(runtime.session)
    except Exception as error:
        log.emit(f"FAIL unexpected {type(error).__name__}")
        log.failed = True
        return
    log.check(
        "cleanup close left no BTC position",
        closed.status is OrderStatus.FILLED and not _btc_positions(leftover),
    )


async def run_stage7(
    runtime: CheckRuntime,
    log: CheckLog,
    request_id: UUID,
) -> None:
    if await _probe_or_stop(runtime, log) is None:
        return
    instruments = await runtime.adapter.list_instruments(runtime.session)
    instrument = _btc_instrument(instruments)
    positions = await runtime.adapter.get_positions(runtime.session)
    open_orders = await runtime.adapter.get_open_orders(runtime.session)
    if _btc_positions(positions) or open_orders:
        log.check("stage 7 refuses existing position or open order", False)
        log.emit("stage 7 refused: a BTC position or an open order already exists")
        return
    log.check("stage 7 refuses existing position or open order", True, "clear")
    meta = await runtime.info.post_info("meta")
    sz_decimals = _btc_sz_decimals(meta)
    mid = _mid_from_raw(await runtime.info.post_info("allMids"))
    size = choose_stage7_size(mid, sz_decimals)
    open_id = new_client_id(request_id, _LEG_STAGE7_OPEN)
    buy = _intent(
        instrument,
        open_id,
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        quantity=size,
        limit_price=None,
        time_in_force=TimeInForce.IOC,
        max_slippage_bps=100,
    )
    unclear = False
    writes_started = False
    try:
        writes_started = True
        try:
            placed = await runtime.adapter.place_order(runtime.session, buy)
        except UnknownOutcome as error:
            unclear = True
            await _stage7_unclear(runtime, log, error)
            return
        except Exception as error:
            if definitely_not_placed(error):
                log.emit("FAIL stage 7 open")
                log.failed = True
            else:
                log.emit(f"FAIL unexpected {type(error).__name__}")
                unclear = True
                await _stage7_unclear(runtime, log, error)
            return
        if not log.check("open BUY MARKET FILLED", placed.status is OrderStatus.FILLED):
            return
        after_open = await runtime.adapter.get_positions(runtime.session)
        opened = _single_btc(after_open)
        opened_size = _btc_size(opened)
        long_ok = (
            opened is not None
            and getattr(opened, "side", None) is PositionSide.LONG
            and opened_size is not None
        )
        if not log.check("BTC long exists", long_ok):
            return
        assert opened_size is not None
        half = opened_size / 2
        partial_id = new_client_id(request_id, _LEG_STAGE7_PARTIAL)
        try:
            partial = await runtime.adapter.close_position(
                runtime.session,
                instrument,
                half,
                partial_id,
                None,
                100,
            )
        except ExchangeRejected as error:
            _print_stage7_close_reject(log, error)
            log.check("partial close FILLED", False)
            return
        except UnknownOutcome as error:
            unclear = True
            await _stage7_unclear(runtime, log, error)
            return
        except Exception as error:
            if definitely_not_placed(error):
                log.emit("FAIL stage 7 partial close")
                log.failed = True
            else:
                log.emit(f"FAIL unexpected {type(error).__name__}")
                unclear = True
                await _stage7_unclear(runtime, log, error)
            return
        log.emit(partial.status.value)
        if not log.check("partial close FILLED", partial.status is OrderStatus.FILLED):
            return
        after_partial = await runtime.adapter.get_positions(runtime.session)
        remaining = _btc_size(_single_btc(after_partial))
        if not log.check("remaining BTC position is the other half", remaining == half):
            return
        full_id = new_client_id(request_id, _LEG_STAGE7_FULL)
        try:
            full = await runtime.adapter.close_position(
                runtime.session,
                instrument,
                None,
                full_id,
                None,
                100,
            )
        except UnknownOutcome as error:
            unclear = True
            await _stage7_unclear(runtime, log, error)
            return
        except Exception as error:
            if definitely_not_placed(error):
                log.emit("FAIL stage 7 full close")
                log.failed = True
            else:
                log.emit(f"FAIL unexpected {type(error).__name__}")
                unclear = True
                await _stage7_unclear(runtime, log, error)
            return
        if not log.check("full close FILLED", full.status is OrderStatus.FILLED):
            return
        after_full = await runtime.adapter.get_positions(runtime.session)
        if not log.check("no BTC position remains", not _btc_positions(after_full)):
            return
        fills_before_replay = await _btc_fill_count(runtime, instrument)
        sends_before = None if runtime.send_count is None else runtime.send_count()
        try:
            replayed = await runtime.adapter.close_position(
                runtime.session,
                instrument,
                None,
                full_id,
                None,
                100,
            )
        except UnknownOutcome as error:
            unclear = True
            await _stage7_unclear(runtime, log, error)
            return
        except Exception as error:
            log.emit(f"FAIL unexpected {type(error).__name__}")
            if definitely_not_placed(error):
                log.failed = True
            else:
                unclear = True
                await _stage7_unclear(runtime, log, error)
            return
        same_id = (
            full.exchange_order_id is not None
            and replayed.exchange_order_id == full.exchange_order_id
        )
        log.check("replay close same exchange order id", same_id)
        after_replay = await runtime.adapter.get_positions(runtime.session)
        no_btc = not _btc_positions(after_replay)
        log.check("no BTC position after replay", no_btc)
        if runtime.send_count is None:
            log.check("replay close sent nothing (inferred)", same_id and no_btc)
        else:
            sends_after = runtime.send_count()
            log.check("replay close sent nothing", sends_after == sends_before)
        fills_after_replay = await _btc_fill_count(runtime, instrument)
        log.check("BTC fill count did not grow", fills_after_replay == fills_before_replay)
        none_id = new_client_id(request_id, _LEG_STAGE7_NONE_SLIP)
        try:
            await runtime.adapter.close_position(
                runtime.session,
                instrument,
                None,
                none_id,
                None,
                None,
            )
            log.check("close_position with max_slippage_bps None refused", False)
        except ValidationFailed:
            log.check("close_position with max_slippage_bps None refused", True)
        except Exception as error:
            log.emit(f"FAIL unexpected {type(error).__name__}")
            log.failed = True
        flat_id = new_client_id(request_id, _LEG_STAGE7_FLAT)
        try:
            await runtime.adapter.close_position(
                runtime.session,
                instrument,
                None,
                flat_id,
                None,
                100,
            )
            log.check("close_position on a flat account refused", False)
        except ValidationFailed as error:
            refused = "no open position" in error.message
            log.check("close_position on a flat account refused", refused)
        except Exception as error:
            log.emit(f"FAIL unexpected {type(error).__name__}")
            log.failed = True
    finally:
        if writes_started and not unclear and log.failed:
            await _stage7_cleanup(runtime, log, request_id, instrument)


def _print_paste(log: CheckLog, stage: int, output: Output, simulated: bool) -> None:
    output("PASTE")
    if simulated:
        output("SIMULATED")
    output(f"stage {stage}")
    for line in log.lines:
        output(line)
    output("STAGE PASS" if not log.failed else "STAGE FAIL")
    output("END PASTE")


async def run_check(
    argv: list[str],
    *,
    output: Output | None = None,
    runtime: CheckRuntime | None = None,
    request_id: UUID | None = None,
    settings: HyperliquidTestnetSecrets | None = None,
) -> int:
    emit = print if output is None else output
    args = parse_args(argv)
    if not args.run:
        print_plan(emit)
        return 0
    if args.stage is None:
        emit("ERROR: --run needs --stage 1|2|3|4|5|6|7")
        return 1
    if args.stage in {2, 3, 4, 5, 6, 7} and not args.allow_orders:
        emit("ERROR: stages 2, 3, 4, 5, 6 and 7 need --allow-orders")
        return 1
    if args.include_website_order and args.stage != 6:
        emit("ERROR: --include-website-order is only for stage 6")
        return 1
    require_testnet_network(HyperliquidNetwork.TESTNET)
    owned = runtime is None
    if runtime is None:
        loaded = _load_settings(emit) if settings is None else settings
        runtime = await build_live_runtime(loaded)
    log = CheckLog()
    run_id = uuid4() if request_id is None else request_id
    try:
        try:
            if args.stage == 1:
                await run_stage1(runtime, log)
            elif args.stage == 2:
                await run_stage2(runtime, log, run_id)
            elif args.stage == 3:
                await run_stage3(runtime, log, run_id)
            elif args.stage == 4:
                await run_stage4(runtime, log, run_id)
            elif args.stage == 5:
                await run_stage5(runtime, log)
            elif args.stage == 6:
                await run_stage6(runtime, log, run_id, args.include_website_order)
            else:
                await run_stage7(runtime, log, run_id)
        except Exception as error:
            log.emit(f"FAIL unexpected {type(error).__name__}")
            if args.stage in {2, 3, 4, 6, 7}:
                log.emit("MANUAL CHECK NEEDED: an order or position may exist")
            log.failed = True
    finally:
        if owned:
            await runtime.close()
    _print_paste(log, args.stage, emit, runtime.simulated)
    return 1 if log.failed else 0


def main() -> None:
    raise SystemExit(asyncio.run(run_check(sys.argv)))


if __name__ == "__main__":
    main()
