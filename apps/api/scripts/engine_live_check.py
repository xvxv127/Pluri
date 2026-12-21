"""Staged live testnet check of the engine. The application never imports this.

Testnet only. One stage per invocation. Nothing is sent until the operator
types the confirmation for that stage. The key, addresses, order ids, venue
ids, client ids, prices, sizes, amounts, leverage values, notes and raw
replies are never printed. CI never runs this.
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

_API_ROOT = Path(__file__).resolve().parents[1]
_SRC = _API_ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import httpx  # noqa: E402
from pydantic import SecretStr, ValidationError  # noqa: E402

from pluri_api.domain.enums import (  # noqa: E402
    ExchangeEnvironment,
    MarginMode,
    OrderSide,
    OrderType,
    RequestType,
    TimeInForce,
)
from pluri_api.domain.ids import derive_client_order_id  # noqa: E402
from pluri_api.domain.models import Instrument, Position  # noqa: E402
from pluri_api.engine.close_plan import NO_POSITION, build_close_spec  # noqa: E402
from pluri_api.engine.enums import LegStatus  # noqa: E402
from pluri_api.engine.executor import Executor, ResultCode  # noqa: E402
from pluri_api.engine.guardrails import (  # noqa: E402
    GuardrailPreflightChecker,
    GuardrailPreSendChecker,
    ReferencePrices,
)
from pluri_api.engine.memory_repository import InMemoryEngineRepository  # noqa: E402
from pluri_api.engine.models import Action, Leg  # noqa: E402
from pluri_api.engine.pause import StorePauseGate  # noqa: E402
from pluri_api.engine.presend import (  # noqa: E402
    OPEN_ORDERS,
    POSITION_OPEN,
    CancelAllPreSendChecker,
    CancelPreSendChecker,
    ClosePreSendChecker,
    SetLeverageChecker,
)
from pluri_api.engine.recovery import RecoveryJob  # noqa: E402
from pluri_api.engine.recovery_ops import OperationRecoveryJob  # noqa: E402
from pluri_api.engine.specs import (  # noqa: E402
    UNIT_QUANTITY,
    CancelAllSpec,
    CancelSpec,
    LegSpec,
    OrderSpec,
    SetLeverageSpec,
)
from pluri_api.engine.tracking import FillTracker, TrackingConfig, TrackingResult  # noqa: E402
from pluri_api.exchanges.hyperliquid.adapter import (  # noqa: E402
    AGENT_SECRET_NAME,
    HyperliquidAdapter,
)
from pluri_api.exchanges.hyperliquid.clock import (  # noqa: E402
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
from pluri_api.exchanges.hyperliquid.reference_price import (  # noqa: E402
    HyperliquidReferencePriceSource,
)
from pluri_api.exchanges.session import AdapterSession  # noqa: E402
from pluri_api.pause_store import MemoryPauseStore  # noqa: E402
from pluri_api.settings import HyperliquidTestnetSecrets  # noqa: E402

TESTNET_INFO_URL = "https://api.hyperliquid-testnet.xyz/info"
ALLOWED_URLS = frozenset({TESTNET_INFO_URL, TESTNET_EXCHANGE_URL})
MAINNET_MARKERS = (
    "https://api.hyperliquid.xyz",
    "hyperliquid.xyz/info",
    "hyperliquid.xyz/exchange",
)
# One engine account ref. The live master address is loaded from .env.local
# and is never printed. Any other account ref is refused.
ALLOWED_ACCOUNT_REFS = frozenset({"engine-live-check"})
LIVE_ACCOUNT_REF = "engine-live-check"
LIVE_USER_ID = "engine-live-check-user"
LIVE_VENUE_SYMBOL = "ETH"
# Venue minimum is 10 USD on the live testnet checks already run. 11 USD is
# that minimum plus a small margin so rounding still clears the floor.
TARGET_NOTIONAL = Decimal("11")
MIN_NOTIONAL = Decimal("10")
# Refuse any single order whose notional is above this.
MAX_NOTIONAL = Decimal("25")
SLIPPAGE_BPS = 100
# Keep the resting BUY inside the G1 500 bps limit-distance cap.
FAR_FRACTION = Decimal("0.96")
RAW_ROOT = _API_ROOT / "captures_raw"
_OX_HEX = re.compile(r"(?i)0x[0-9a-f]+")
_LONG_DIGITS = re.compile(r"\d{6,}")
_HEX32 = re.compile(r"(?i)(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])")
Output = Callable[[object], None]
Confirm = Callable[[], str]


def redact_exchange_text(text: str) -> str:
    """Hide addresses, client ids and long digit runs. Same idea as the adapter check."""
    hidden = _OX_HEX.sub("<redacted>", text)
    hidden = _HEX32.sub("<redacted>", hidden)
    return _LONG_DIGITS.sub("<redacted>", hidden)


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


def require_allowed_account(account_ref: str) -> None:
    if account_ref not in ALLOWED_ACCOUNT_REFS:
        raise SystemExit("refusing to run against an account that is not allowlisted")


def confirmation_phrase(stage: int) -> str:
    return f"YES STAGE {stage} SEND REAL TESTNET ORDERS"


def require_confirmation(stage: int, confirm: Confirm, output: Output) -> None:
    phrase = confirmation_phrase(stage)
    output(f"stage {stage} will send real TESTNET orders")
    output(f"type {phrase} to continue")
    answer = confirm()
    if not isinstance(answer, str) or answer.strip() != phrase:
        output("refused: confirmation missing")
        raise SystemExit(1)


def guard_notional(notional: Decimal) -> None:
    if not isinstance(notional, Decimal) or not notional.is_finite() or notional <= 0:
        raise SystemExit("refusing an order whose notional cannot be checked")
    if notional > MAX_NOTIONAL:
        raise SystemExit("refusing an order above the max notional")


def choose_size(price: Decimal, lot_size: Decimal, target: Decimal = TARGET_NOTIONAL) -> Decimal:
    if not isinstance(price, Decimal) or not price.is_finite() or price <= 0:
        raise SystemExit("price is invalid")
    if not isinstance(lot_size, Decimal) or lot_size <= 0:
        raise SystemExit("lot size is invalid")
    units = (target / price / lot_size).to_integral_value(rounding=ROUND_UP)
    size = units * lot_size
    if size <= 0:
        size = lot_size
    if size * price < MIN_NOTIONAL:
        raise SystemExit("notional is below the minimum")
    guard_notional(size * price)
    return size


def choose_far_price(mid: Decimal, tick_size: Decimal, sz_decimals: int | None) -> Decimal:
    if not isinstance(mid, Decimal) or not mid.is_finite() or mid <= 0:
        raise SystemExit("mid price is invalid")
    raw = mid * FAR_FRACTION
    if sz_decimals is not None:
        price = round_price(raw, sz_decimals, PriceDirection.DOWN)
        if not is_valid_price(price, sz_decimals):
            raise SystemExit("limit price is invalid")
        return price
    steps = (raw / tick_size).to_integral_value(rounding=ROUND_DOWN)
    price = steps * tick_size
    if price <= 0:
        raise SystemExit("limit price is invalid")
    return price


class WallClock:
    def now_ms(self) -> int:
        return int(time.time() * 1000)


class AsyncioSleeper:
    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


class CountingAdapter:
    """Count set_leverage calls. Every other call is passed through."""

    def __init__(self, inner: object) -> None:
        self._inner = inner
        self.set_leverage_calls = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def set_leverage(self, *args: object, **kwargs: object) -> object:
        self.set_leverage_calls += 1
        return await self._inner.set_leverage(*args, **kwargs)  # type: ignore[attr-defined]


class DevLegSessionProvider:
    """Dev-only session opener. Production wiring and encryption are out of scope."""

    def __init__(self, adapter: object, session: AdapterSession) -> None:
        require_allowed_account(session.account_ref)
        if session.environment is not ExchangeEnvironment.TESTNET:
            raise SystemExit("refusing to run against a network that is not testnet")
        self._adapter = adapter
        self._session = session

    @asynccontextmanager
    async def open(self, user_id: str, account_ref: str, exchange_code: str):
        del user_id
        require_allowed_account(account_ref)
        if account_ref != self._session.account_ref:
            raise SystemExit("refusing to run against an account that is not allowlisted")
        if exchange_code != self._session.exchange_code:
            raise SystemExit("refusing to run against an exchange that is not allowlisted")
        yield self._adapter, self._session


@dataclass
class EngineRuntime:
    adapter: object
    session: AdapterSession
    venue_symbol: str
    read_mid: Callable[[], Awaitable[Decimal]]
    sz_decimals: int | None
    close: Callable[[], Awaitable[None]]
    simulated: bool = False
    capture_dir: Path | None = None
    info: object | None = None


@dataclass
class StageLog:
    lines: list[str] = field(default_factory=list)
    failed: bool = False

    def emit(self, line: str) -> None:
        self.lines.append(redact_exchange_text(line))

    def fail(self, line: str) -> None:
        self.emit(line)
        self.failed = True


class _RecordingTransport(httpx.AsyncBaseTransport):
    """Write each raw reply body to captures_raw. Never print it."""

    def __init__(self, inner: httpx.AsyncBaseTransport, folder: Path, prefix: str) -> None:
        self._inner = inner
        self._folder = folder
        self._prefix = prefix
        self._count = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await self._inner.handle_async_request(request)
        body = await response.aread()
        self._count += 1
        path = self._folder / f"{self._prefix}-{self._count:03d}.bin"
        path.write_bytes(body)
        return httpx.Response(
            status_code=response.status_code,
            headers=response.headers,
            content=body,
            request=request,
        )

    async def aclose(self) -> None:
        await self._inner.aclose()


def _load_settings(output: Output) -> HyperliquidTestnetSecrets:
    try:
        return HyperliquidTestnetSecrets()
    except (ValidationError, Exception):
        output("ERROR")
        raise SystemExit(1) from None


def _session(account_ref: str, secret: SecretStr, exchange_code: str) -> AdapterSession:
    secrets = {AGENT_SECRET_NAME: secret} if exchange_code == "hyperliquid" else {}
    return AdapterSession(
        account_ref=account_ref,
        exchange_code=exchange_code,
        environment=ExchangeEnvironment.TESTNET,
        secrets=secrets,
    )


def _new_capture_dir(stage: int) -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    folder = RAW_ROOT / f"engine-live-check-stage{stage}-{stamp}"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


async def build_live_runtime(
    settings: HyperliquidTestnetSecrets, stage: int
) -> EngineRuntime:
    require_testnet_network(HyperliquidNetwork.TESTNET)
    require_allowed_account(LIVE_ACCOUNT_REF)
    folder = _new_capture_dir(stage)
    def clock() -> int:
        return int(time.time() * 1000)
    info_http = httpx.AsyncClient(
        timeout=10.0,
        follow_redirects=False,
        transport=_RecordingTransport(httpx.AsyncHTTPTransport(), folder, "info"),
    )
    exchange_transport = _RecordingTransport(
        httpx.AsyncHTTPTransport(), folder, "exchange"
    )
    info = HyperliquidInfoClient(HyperliquidNetwork.TESTNET, info_http)
    exchange = HyperliquidExchangeClient(
        HyperliquidNetwork.TESTNET, transport=exchange_transport
    )
    require_allowed(info._url)
    require_allowed(exchange._url)

    async def probe() -> object:
        return await probe_exchange_clock(info_http, clock, HyperliquidNetwork.TESTNET)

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
    session = _session(LIVE_ACCOUNT_REF, settings.hl_testnet_agent_private_key, "hyperliquid")
    raw_meta = await info.post_info("meta")
    sz_decimals = None
    if isinstance(raw_meta, dict):
        for item in parse_universe(raw_meta):
            if item.instrument.venue_symbol == LIVE_VENUE_SYMBOL:
                sz_decimals = item.sz_decimals
                break
    if sz_decimals is None:
        await adapter.aclose()
        await exchange.aclose()
        await info_http.aclose()
        raise SystemExit("ETH is not in the universe")

    async def read_mid() -> Decimal:
        raw = await info.post_info("allMids")
        if not isinstance(raw, dict) or LIVE_VENUE_SYMBOL not in raw:
            raise SystemExit("ETH mid price is missing")
        try:
            mid = Decimal(str(raw[LIVE_VENUE_SYMBOL]))
        except Exception:
            raise SystemExit("ETH mid price is missing") from None
        if not mid.is_finite() or mid <= 0:
            raise SystemExit("ETH mid price is missing")
        return mid

    async def close() -> None:
        await adapter.aclose()
        await exchange.aclose()
        await info_http.aclose()

    return EngineRuntime(
        adapter=adapter,
        session=session,
        venue_symbol=LIVE_VENUE_SYMBOL,
        read_mid=read_mid,
        sz_decimals=sz_decimals,
        close=close,
        simulated=False,
        capture_dir=folder,
        info=info,
    )


def _pending_leg(
    request_id: UUID,
    leg_id: UUID,
    account_ref: str,
    exchange_code: str,
    quantity: Decimal,
) -> Leg:
    return Leg(
        request_id=request_id,
        leg_id=leg_id,
        account_ref=account_ref,
        exchange_code=exchange_code,
        quantity=quantity,
        status=LegStatus.PENDING,
        filled_quantity=Decimal("0"),
    )


async def _store(
    repo: InMemoryEngineRepository,
    user_id: str,
    kind: RequestType,
    spec: LegSpec,
    quantity: Decimal,
    account_ref: str,
    exchange_code: str,
    now_ms: int,
) -> tuple[UUID, UUID]:
    request_id = uuid4()
    leg_id = uuid4()
    leg = _pending_leg(request_id, leg_id, account_ref, exchange_code, quantity)
    await repo.create_action(
        user_id,
        Action(request_id=request_id, legs=(leg,)),
        kind,
        f"engine-live-{kind.value}-{request_id.hex}",
        now_ms,
        {leg_id: spec},
    )
    return request_id, leg_id


async def _reason_code(repo: InMemoryEngineRepository, user_id: str, leg_id: UUID) -> str | None:
    events = await repo.list_events(user_id, leg_id)
    for record in reversed(events):
        if record.event_type == "PreflightFailed":
            reason = record.payload.get("reason")
            if isinstance(reason, str) and reason:
                return reason
    return None


def _print_leg(
    log: StageLog, label: str, status: LegStatus, result: str, reason: str | None
) -> None:
    line = f"leg {label} status {status.value} result {result}"
    if reason:
        line = f"{line} reason {reason}"
    log.emit(line)


async def _instrument(runtime: EngineRuntime) -> Instrument:
    instruments = await runtime.adapter.list_instruments(runtime.session)  # type: ignore[attr-defined]
    for item in instruments:
        if item.venue_symbol == runtime.venue_symbol:
            return item
    raise SystemExit("target instrument is missing")


async def _eth_position(runtime: EngineRuntime, instrument: Instrument) -> Position | None:
    positions = await runtime.adapter.get_positions(runtime.session)  # type: ignore[attr-defined]
    for item in positions:
        if item.instrument.canonical_symbol == instrument.canonical_symbol and item.size > 0:
            return item
    return None


async def _eth_open_orders(runtime: EngineRuntime, instrument: Instrument) -> int:
    orders = await runtime.adapter.get_open_orders(runtime.session)  # type: ignore[attr-defined]
    return sum(
        1
        for item in orders
        if item.instrument_symbol == instrument.canonical_symbol
    )


class _SimulatedPrices:
    """TEST ONLY. Oracle and mid both come from the simulated mid reader."""

    def __init__(self, read_mid: Callable[[], Awaitable[Decimal]]) -> None:
        self._read_mid = read_mid

    async def prices_for(self, instrument: Instrument) -> ReferencePrices:
        del instrument
        mid = await self._read_mid()
        return ReferencePrices(mid, mid, time.time())


def _open_checker(
    runtime: EngineRuntime, repo: InMemoryEngineRepository
) -> GuardrailPreSendChecker:
    if runtime.simulated:
        prices: object = _SimulatedPrices(runtime.read_mid)
    else:
        if runtime.info is None:
            raise SystemExit("price source is missing")
        prices = HyperliquidReferencePriceSource(runtime.info)  # type: ignore[arg-type]
    return GuardrailPreSendChecker(
        GuardrailPreflightChecker(
            prices,  # type: ignore[arg-type]
            runtime.adapter,  # type: ignore[arg-type]
            open_orders=runtime.adapter,  # type: ignore[arg-type]
            instruments=runtime.adapter,  # type: ignore[arg-type]
            inflight=repo,
        )
    )


def _jobs(
    repo: InMemoryEngineRepository,
    provider: DevLegSessionProvider,
    clock: object,
    sleeper: object,
    runtime: EngineRuntime,
) -> tuple[Executor, RecoveryJob, OperationRecoveryJob, FillTracker]:
    executor = Executor(
        repo,
        provider,
        clock,  # type: ignore[arg-type]
        sleeper,  # type: ignore[arg-type]
        presend_checker=ClosePreSendChecker(),
        cancel_checker=CancelPreSendChecker(),
        cancel_all_checker=CancelAllPreSendChecker(),
        leverage_checker=SetLeverageChecker(),
        pause_gate=StorePauseGate(MemoryPauseStore()),
        open_checker=_open_checker(runtime, repo),
    )
    recovery = RecoveryJob(repo, provider, clock, sleeper)  # type: ignore[arg-type]
    ops = OperationRecoveryJob(repo, provider, clock, sleeper)  # type: ignore[arg-type]
    tracker = FillTracker(
        repo,
        provider,
        clock,  # type: ignore[arg-type]
        sleeper,  # type: ignore[arg-type]
        TrackingConfig(min_interval_s=0),
    )
    return executor, recovery, ops, tracker


async def _open_market(
    runtime: EngineRuntime,
    repo: InMemoryEngineRepository,
    executor: Executor,
    clock: object,
    instrument: Instrument,
    log: StageLog,
) -> tuple[UUID, UUID, object]:
    mid = await runtime.read_mid()
    size = choose_size(mid, instrument.lot_size)
    if runtime.sz_decimals is not None and not is_valid_size(size, runtime.sz_decimals):
        raise SystemExit("size is invalid")
    spec = OrderSpec.model_validate(
        {
            "instrument": instrument,
            "order_side": OrderSide.BUY,
            "order_type": OrderType.MARKET,
            "quantity": size,
            "limit_price": None,
            "time_in_force": TimeInForce.IOC,
            "reduce_only": False,
            "max_slippage_bps": SLIPPAGE_BPS,
        }
    )
    request_id, leg_id = await _store(
        repo,
        LIVE_USER_ID,
        RequestType.OPEN,
        spec,
        size,
        runtime.session.account_ref,
        runtime.session.exchange_code,
        clock.now_ms(),  # type: ignore[attr-defined]
    )
    report = await executor.execute_stored_action(LIVE_USER_ID, request_id)
    return request_id, leg_id, report


async def _open_far_limit(
    runtime: EngineRuntime,
    repo: InMemoryEngineRepository,
    executor: Executor,
    clock: object,
    instrument: Instrument,
) -> tuple[UUID, UUID, object]:
    mid = await runtime.read_mid()
    price = choose_far_price(mid, instrument.tick_size, runtime.sz_decimals)
    size = choose_size(price, instrument.lot_size)
    if runtime.sz_decimals is not None and not is_valid_size(size, runtime.sz_decimals):
        raise SystemExit("size is invalid")
    spec = OrderSpec.model_validate(
        {
            "instrument": instrument,
            "order_side": OrderSide.BUY,
            "order_type": OrderType.LIMIT,
            "quantity": size,
            "limit_price": price,
            "time_in_force": TimeInForce.GTC,
            "reduce_only": False,
        }
    )
    request_id, leg_id = await _store(
        repo,
        LIVE_USER_ID,
        RequestType.OPEN,
        spec,
        size,
        runtime.session.account_ref,
        runtime.session.exchange_code,
        clock.now_ms(),  # type: ignore[attr-defined]
    )
    report = await executor.execute_stored_action(LIVE_USER_ID, request_id)
    return request_id, leg_id, report


async def _run_recovery_and_ops(
    recovery: RecoveryJob, ops: OperationRecoveryJob, log: StageLog, label: str
) -> None:
    recovered = await recovery.run_once()
    ops_report = await ops.run_once()
    if not recovered.legs and not ops_report.legs:
        log.emit(f"{label} recovery none")
        return
    for item in recovered.legs:
        extra = f" error {item.error_class}" if item.error_class else ""
        log.emit(f"{label} recovery {item.result.value}{extra}")
    for item in ops_report.legs:
        extra = f" error {item.error_class}" if item.error_class else ""
        log.emit(f"{label} ops-recovery {item.result.value}{extra}")


async def _run_tracker(tracker: FillTracker, log: StageLog, label: str) -> list[object]:
    report = await tracker.run_once()
    if not report.legs:
        log.emit(f"{label} tracker none")
        return []
    for item in report.legs:
        extra = f" error {item.error_class}" if item.error_class else ""
        log.emit(f"{label} tracker {item.result.value}{extra}")
    return list(report.legs)


def _cleanup(log: StageLog, text: str) -> None:
    log.emit(f"cleanup {text}")
    log.emit("captures_raw files must never be attached to chats")


async def run_stage1(
    runtime: EngineRuntime,
    repo: InMemoryEngineRepository,
    clock: object,
    sleeper: object,
    log: StageLog,
) -> None:
    adapter = CountingAdapter(runtime.adapter)
    provider = DevLegSessionProvider(adapter, runtime.session)
    executor, recovery, ops, tracker = _jobs(repo, provider, clock, sleeper, runtime)
    instrument = await _instrument(runtime)
    _request_id, leg_id, report = await _open_market(
        runtime, repo, executor, clock, instrument, log
    )
    item = report.legs[0]
    reason = await _reason_code(repo, LIVE_USER_ID, leg_id)
    _print_leg(log, "OPEN", item.leg.status, item.result.value, reason)
    if item.leg.status is not LegStatus.FILLED or item.result is not ResultCode.SENT_RECORDED:
        log.fail("FAIL OPEN was not FILLED SENT_RECORDED")
        _cleanup(log, "an ETH position or open order may exist; close or cancel it by hand")
        return
    before = item.leg.status
    await _run_recovery_and_ops(recovery, ops, log, "after-open")
    tracked = await _run_tracker(tracker, log, "after-open")
    after = await repo.get_leg(LIVE_USER_ID, leg_id)
    if after.status is not before or tracked:
        log.fail("FAIL recovery or tracker changed a filled leg")
        _cleanup(log, "an ETH position may be open; close it by hand")
        return
    log.emit("PASS stage 1")
    _cleanup(log, "an ETH position is open; run stage 5 later to close it")


async def run_stage2(
    runtime: EngineRuntime,
    repo: InMemoryEngineRepository,
    clock: object,
    sleeper: object,
    log: StageLog,
) -> None:
    adapter = CountingAdapter(runtime.adapter)
    provider = DevLegSessionProvider(adapter, runtime.session)
    executor, _recovery, _ops, tracker = _jobs(repo, provider, clock, sleeper, runtime)
    instrument = await _instrument(runtime)
    open_request, open_leg, report = await _open_far_limit(
        runtime, repo, executor, clock, instrument
    )
    item = report.legs[0]
    reason = await _reason_code(repo, LIVE_USER_ID, open_leg)
    _print_leg(log, "OPEN", item.leg.status, item.result.value, reason)
    if item.leg.status is not LegStatus.OPEN or item.result is not ResultCode.SENT_RECORDED:
        log.fail("FAIL OPEN was not OPEN SENT_RECORDED")
        _cleanup(log, "an ETH order or position may exist; cancel or close it by hand")
        return
    tracked = await _run_tracker(tracker, log, "after-open")
    if len(tracked) != 1 or tracked[0].result is not TrackingResult.UNCHANGED:
        log.fail("FAIL tracker was not UNCHANGED")
        _cleanup(log, "an ETH resting order may still be open; cancel it by hand")
        return
    stored = await repo.get_leg(LIVE_USER_ID, open_leg)
    if not stored.attempts:
        log.fail("FAIL OPEN has no attempt")
        _cleanup(log, "an ETH resting order may still be open; cancel it by hand")
        return
    target = derive_client_order_id(open_request, open_leg, stored.attempts[-1].attempt_no)
    cancel_spec = CancelSpec(instrument=instrument, target_order_ref=target)
    cancel_request, cancel_leg = await _store(
        repo,
        LIVE_USER_ID,
        RequestType.CANCEL,
        cancel_spec,
        UNIT_QUANTITY,
        runtime.session.account_ref,
        runtime.session.exchange_code,
        clock.now_ms(),  # type: ignore[attr-defined]
    )
    cancel_report = await executor.execute_stored_action(LIVE_USER_ID, cancel_request)
    cancel_item = cancel_report.legs[0]
    cancel_reason = await _reason_code(repo, LIVE_USER_ID, cancel_leg)
    _print_leg(
        log, "CANCEL", cancel_item.leg.status, cancel_item.result.value, cancel_reason
    )
    if (
        cancel_item.leg.status is not LegStatus.DONE
        or cancel_item.result is not ResultCode.SENT_RECORDED
    ):
        log.fail("FAIL CANCEL was not DONE SENT_RECORDED")
        _cleanup(log, "an ETH resting order may still be open; cancel it by hand")
        return
    tracked_after = await _run_tracker(tracker, log, "after-cancel")
    original = await repo.get_leg(LIVE_USER_ID, open_leg)
    _print_leg(log, "OPEN", original.status, "TRACKED", None)
    if (
        original.status is not LegStatus.CANCELLED
        or original.filled_quantity != 0
        or not tracked_after
    ):
        log.fail("FAIL original leg was not CANCELLED with fill 0")
        _cleanup(log, "an ETH resting order may still be open; cancel it by hand")
        return
    log.emit("PASS stage 2")
    _cleanup(log, "the stage 2 order is cancelled; an earlier ETH position may still be open")


async def run_stage3(
    runtime: EngineRuntime,
    repo: InMemoryEngineRepository,
    clock: object,
    sleeper: object,
    log: StageLog,
) -> None:
    adapter = CountingAdapter(runtime.adapter)
    provider = DevLegSessionProvider(adapter, runtime.session)
    executor, _recovery, _ops, tracker = _jobs(repo, provider, clock, sleeper, runtime)
    instrument = await _instrument(runtime)
    _open_request, open_leg, report = await _open_far_limit(
        runtime, repo, executor, clock, instrument
    )
    item = report.legs[0]
    reason = await _reason_code(repo, LIVE_USER_ID, open_leg)
    _print_leg(log, "OPEN", item.leg.status, item.result.value, reason)
    if item.leg.status is not LegStatus.OPEN or item.result is not ResultCode.SENT_RECORDED:
        log.fail("FAIL OPEN was not OPEN SENT_RECORDED")
        _cleanup(log, "an ETH order or position may exist; cancel or close it by hand")
        return
    live_leverage = await runtime.adapter.get_leverage(runtime.session, instrument)  # type: ignore[attr-defined]
    target_leverage = live_leverage.leverage + 1
    if target_leverage > instrument.max_leverage:
        target_leverage = live_leverage.leverage - 1
    if target_leverage < 1:
        log.fail("FAIL no different leverage value is available")
        _cleanup(log, "an ETH resting order may still be open; cancel it by hand")
        return
    lev_spec = SetLeverageSpec(
        instrument=instrument,
        leverage=target_leverage,
        margin_mode=MarginMode.CROSS,
    )
    lev_request, lev_leg = await _store(
        repo,
        LIVE_USER_ID,
        RequestType.SET_LEVERAGE,
        lev_spec,
        UNIT_QUANTITY,
        runtime.session.account_ref,
        runtime.session.exchange_code,
        clock.now_ms(),  # type: ignore[attr-defined]
    )
    lev_report = await executor.execute_stored_action(LIVE_USER_ID, lev_request)
    lev_item = lev_report.legs[0]
    lev_reason = await _reason_code(repo, LIVE_USER_ID, lev_leg)
    _print_leg(log, "SET_LEVERAGE", lev_item.leg.status, lev_item.result.value, lev_reason)
    expected_reasons = {OPEN_ORDERS, POSITION_OPEN}
    if (
        lev_item.result is not ResultCode.PRESEND_REFUSED
        or lev_reason not in expected_reasons
        or adapter.set_leverage_calls != 0
    ):
        log.fail("FAIL SET_LEVERAGE was not PRESEND_REFUSED")
        _cleanup(log, "an ETH resting order may still be open; cancel it by hand")
        return
    log.emit(f"SET_LEVERAGE refused {lev_reason}")
    if lev_reason == POSITION_OPEN:
        log.emit("OPEN_ORDERS branch was not exercised live")
    cancel_all_spec = CancelAllSpec(
        exchange_code=instrument.exchange_code, instrument=instrument
    )
    first_request, first_leg = await _store(
        repo,
        LIVE_USER_ID,
        RequestType.CANCEL_ALL,
        cancel_all_spec,
        UNIT_QUANTITY,
        runtime.session.account_ref,
        runtime.session.exchange_code,
        clock.now_ms(),  # type: ignore[attr-defined]
    )
    first_report = await executor.execute_stored_action(LIVE_USER_ID, first_request)
    first_item = first_report.legs[0]
    first_reason = await _reason_code(repo, LIVE_USER_ID, first_leg)
    _print_leg(log, "CANCEL_ALL", first_item.leg.status, first_item.result.value, first_reason)
    if (
        first_item.leg.status is not LegStatus.DONE
        or first_item.result is not ResultCode.SENT_RECORDED
    ):
        log.fail("FAIL CANCEL_ALL was not DONE SENT_RECORDED")
        _cleanup(log, "an ETH resting order may still be open; cancel it by hand")
        return
    await _run_tracker(tracker, log, "after-cancel-all")
    second_request, second_leg = await _store(
        repo,
        LIVE_USER_ID,
        RequestType.CANCEL_ALL,
        cancel_all_spec,
        UNIT_QUANTITY,
        runtime.session.account_ref,
        runtime.session.exchange_code,
        clock.now_ms(),  # type: ignore[attr-defined]
    )
    second_report = await executor.execute_stored_action(LIVE_USER_ID, second_request)
    second_item = second_report.legs[0]
    second_reason = await _reason_code(repo, LIVE_USER_ID, second_leg)
    _print_leg(
        log, "CANCEL_ALL", second_item.leg.status, second_item.result.value, second_reason
    )
    if (
        second_item.result is not ResultCode.PRESEND_REFUSED
        or second_reason != "NO_OPEN_ORDERS"
    ):
        log.fail("FAIL second CANCEL_ALL was not PRESEND_REFUSED NO_OPEN_ORDERS")
        _cleanup(log, "check ETH open orders by hand")
        return
    log.emit("PASS stage 3")
    _cleanup(log, "ETH open orders from this stage are cancelled; a position may still be open")


async def run_stage4(
    runtime: EngineRuntime,
    repo: InMemoryEngineRepository,
    clock: object,
    sleeper: object,
    log: StageLog,
) -> None:
    adapter = CountingAdapter(runtime.adapter)
    provider = DevLegSessionProvider(adapter, runtime.session)
    executor, _recovery, _ops, _tracker = _jobs(repo, provider, clock, sleeper, runtime)
    instrument = await _instrument(runtime)
    position = await _eth_position(runtime, instrument)
    open_count = await _eth_open_orders(runtime, instrument)
    if position is not None or open_count > 0:
        log.fail("FAIL stage 4 needs no ETH position and no ETH open order")
        log.emit("run stage 5 first if a position is open")
        _cleanup(log, "close any ETH position and cancel any ETH order by hand, then retry")
        return
    original = await runtime.adapter.get_leverage(runtime.session, instrument)  # type: ignore[attr-defined]
    if original.margin_mode is not MarginMode.CROSS:
        log.fail("FAIL live leverage is not cross")
        _cleanup(log, "set ETH leverage back by hand if it changed")
        return
    chosen = original.leverage + 1
    if chosen > instrument.max_leverage:
        chosen = original.leverage - 1
    if chosen < 1 or chosen == original.leverage:
        log.fail("FAIL no different leverage value is available")
        _cleanup(log, "ETH leverage was not changed")
        return
    spec = SetLeverageSpec(
        instrument=instrument, leverage=chosen, margin_mode=MarginMode.CROSS
    )
    request_id, leg_id = await _store(
        repo,
        LIVE_USER_ID,
        RequestType.SET_LEVERAGE,
        spec,
        UNIT_QUANTITY,
        runtime.session.account_ref,
        runtime.session.exchange_code,
        clock.now_ms(),  # type: ignore[attr-defined]
    )
    report = await executor.execute_stored_action(LIVE_USER_ID, request_id)
    item = report.legs[0]
    reason = await _reason_code(repo, LIVE_USER_ID, leg_id)
    _print_leg(log, "SET_LEVERAGE", item.leg.status, item.result.value, reason)
    after = await runtime.adapter.get_leverage(runtime.session, instrument)  # type: ignore[attr-defined]
    if (
        item.leg.status is not LegStatus.DONE
        or item.result is not ResultCode.SENT_RECORDED
        or after.leverage != chosen
        or after.margin_mode is not MarginMode.CROSS
    ):
        log.fail("FAIL SET_LEVERAGE was not DONE with a matching read")
        _cleanup(log, "set ETH leverage back to the starting value by hand")
        return
    restore = SetLeverageSpec(
        instrument=instrument,
        leverage=original.leverage,
        margin_mode=MarginMode.CROSS,
    )
    restore_request, restore_leg = await _store(
        repo,
        LIVE_USER_ID,
        RequestType.SET_LEVERAGE,
        restore,
        UNIT_QUANTITY,
        runtime.session.account_ref,
        runtime.session.exchange_code,
        clock.now_ms(),  # type: ignore[attr-defined]
    )
    restore_report = await executor.execute_stored_action(LIVE_USER_ID, restore_request)
    restore_item = restore_report.legs[0]
    restore_reason = await _reason_code(repo, LIVE_USER_ID, restore_leg)
    _print_leg(
        log,
        "SET_LEVERAGE",
        restore_item.leg.status,
        restore_item.result.value,
        restore_reason,
    )
    restored = await runtime.adapter.get_leverage(runtime.session, instrument)  # type: ignore[attr-defined]
    if (
        restore_item.leg.status is not LegStatus.DONE
        or restore_item.result is not ResultCode.SENT_RECORDED
        or restored.leverage != original.leverage
        or restored.margin_mode is not original.margin_mode
    ):
        log.fail("FAIL leverage was not restored")
        _cleanup(log, "set ETH leverage back to the starting value by hand")
        return
    isolated = SetLeverageSpec(
        instrument=instrument,
        leverage=original.leverage,
        margin_mode=MarginMode.ISOLATED,
    )
    iso_request, iso_leg = await _store(
        repo,
        LIVE_USER_ID,
        RequestType.SET_LEVERAGE,
        isolated,
        UNIT_QUANTITY,
        runtime.session.account_ref,
        runtime.session.exchange_code,
        clock.now_ms(),  # type: ignore[attr-defined]
    )
    iso_report = await executor.execute_stored_action(LIVE_USER_ID, iso_request)
    iso_item = iso_report.legs[0]
    iso_reason = await _reason_code(repo, LIVE_USER_ID, iso_leg)
    _print_leg(log, "SET_LEVERAGE", iso_item.leg.status, iso_item.result.value, iso_reason)
    refused = {
        ResultCode.NOT_SENT_RECORDED,
        ResultCode.PRESEND_REFUSED,
        ResultCode.REFUSED_RECORDED,
        ResultCode.UNCLEAR_RECORDED,
    }
    still = await runtime.adapter.get_leverage(runtime.session, instrument)  # type: ignore[attr-defined]
    if iso_item.result not in refused or still.margin_mode is not MarginMode.CROSS:
        log.fail("FAIL isolated SET_LEVERAGE was not refused")
        _cleanup(log, "check ETH leverage by hand")
        return
    log.emit(f"isolated SET_LEVERAGE result {iso_item.result.value}")
    log.emit("PASS stage 4")
    _cleanup(log, "ETH leverage is back to the starting value; the account should be flat")


async def run_stage5(
    runtime: EngineRuntime,
    repo: InMemoryEngineRepository,
    clock: object,
    sleeper: object,
    log: StageLog,
) -> None:
    adapter = CountingAdapter(runtime.adapter)
    provider = DevLegSessionProvider(adapter, runtime.session)
    executor, recovery, ops, tracker = _jobs(repo, provider, clock, sleeper, runtime)
    instrument = await _instrument(runtime)
    position = await _eth_position(runtime, instrument)
    if position is None:
        spec = OrderSpec.model_validate(
            {
                "instrument": instrument,
                "order_side": OrderSide.SELL,
                "order_type": OrderType.MARKET,
                "quantity": instrument.lot_size,
                "limit_price": None,
                "time_in_force": TimeInForce.IOC,
                "reduce_only": True,
                "max_slippage_bps": SLIPPAGE_BPS,
                "position_side": "LONG",
            }
        )
        request_id, leg_id = await _store(
            repo,
            LIVE_USER_ID,
            RequestType.CLOSE,
            spec,
            instrument.lot_size,
            runtime.session.account_ref,
            runtime.session.exchange_code,
            clock.now_ms(),  # type: ignore[attr-defined]
        )
        report = await executor.execute_stored_action(LIVE_USER_ID, request_id)
        item = report.legs[0]
        reason = await _reason_code(repo, LIVE_USER_ID, leg_id)
        _print_leg(log, "CLOSE", item.leg.status, item.result.value, reason)
        if item.result is not ResultCode.PRESEND_REFUSED or reason != NO_POSITION:
            log.fail("FAIL flat CLOSE was not PRESEND_REFUSED NO_POSITION")
            _cleanup(log, "check the ETH position by hand")
            return
        log.emit("account was already flat")
        log.emit("PASS stage 5")
        _cleanup(log, "the ETH account is flat")
        return
    spec = build_close_spec(position, SLIPPAGE_BPS)
    request_id, leg_id = await _store(
        repo,
        LIVE_USER_ID,
        RequestType.CLOSE,
        spec,
        spec.quantity,
        runtime.session.account_ref,
        runtime.session.exchange_code,
        clock.now_ms(),  # type: ignore[attr-defined]
    )
    report = await executor.execute_stored_action(LIVE_USER_ID, request_id)
    item = report.legs[0]
    reason = await _reason_code(repo, LIVE_USER_ID, leg_id)
    _print_leg(log, "CLOSE", item.leg.status, item.result.value, reason)
    if item.leg.status is not LegStatus.FILLED or item.result is not ResultCode.SENT_RECORDED:
        log.fail("FAIL CLOSE was not FILLED SENT_RECORDED")
        _cleanup(log, "an ETH position may still be open; close it by hand")
        return
    await _run_recovery_and_ops(recovery, ops, log, "after-close")
    await _run_tracker(tracker, log, "after-close")
    leftover = await _eth_position(runtime, instrument)
    if leftover is not None:
        log.fail("FAIL ETH position is not flat")
        _cleanup(log, "an ETH position may still be open; close it by hand")
        return
    log.emit("PASS stage 5")
    _cleanup(log, "the ETH account is flat")


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(add_help=True)
    parser.add_argument("--stage", type=int, choices=(1, 2, 3, 4, 5))
    return parser.parse_args(argv[1:])


def print_plan(output: Output) -> None:
    output("engine live testnet check")
    output("testnet only; mainnet is refused")
    output("exactly one stage runs per invocation: --stage 1|2|3|4|5")
    output("each stage asks for a typed confirmation before any order")
    output("the in-memory engine store is used; no database")
    output("instrument is ETH perpetual only")
    output("captures_raw files must never be attached to chats")


def _print_summary(log: StageLog, stage: int, output: Output) -> None:
    output("PASTE")
    output(f"stage {stage}")
    for line in log.lines:
        output(line)
    output("STAGE PASS" if not log.failed else "STAGE FAIL")
    output("END PASTE")


async def run_check(
    argv: list[str],
    *,
    output: Output | None = None,
    runtime: EngineRuntime | None = None,
    confirm: Confirm | None = None,
    settings: HyperliquidTestnetSecrets | None = None,
    clock: object | None = None,
    sleeper: object | None = None,
    repo: InMemoryEngineRepository | None = None,
) -> int:
    emit = print if output is None else output
    args = parse_args(argv)
    if args.stage is None:
        print_plan(emit)
        return 0
    ask = confirm if confirm is not None else (lambda: input())
    try:
        require_confirmation(args.stage, ask, emit)
    except SystemExit:
        return 1
    owned = runtime is None
    if runtime is None:
        loaded = _load_settings(emit) if settings is None else settings
        runtime = await build_live_runtime(loaded, args.stage)
    require_allowed_account(runtime.session.account_ref)
    if runtime.session.environment is not ExchangeEnvironment.TESTNET:
        emit("refusing to run against a network that is not testnet")
        return 1
    used_clock = WallClock() if clock is None else clock
    used_sleeper = AsyncioSleeper() if sleeper is None else sleeper
    used_repo = InMemoryEngineRepository() if repo is None else repo
    log = StageLog()
    try:
        try:
            if args.stage == 1:
                await run_stage1(runtime, used_repo, used_clock, used_sleeper, log)
            elif args.stage == 2:
                await run_stage2(runtime, used_repo, used_clock, used_sleeper, log)
            elif args.stage == 3:
                await run_stage3(runtime, used_repo, used_clock, used_sleeper, log)
            elif args.stage == 4:
                await run_stage4(runtime, used_repo, used_clock, used_sleeper, log)
            else:
                await run_stage5(runtime, used_repo, used_clock, used_sleeper, log)
        except SystemExit as error:
            log.fail(f"FAIL {error}")
        except Exception as error:
            log.fail(f"FAIL unexpected {type(error).__name__}")
            log.emit("MANUAL CHECK NEEDED: an order or position may exist")
    finally:
        if owned:
            await runtime.close()
    _print_summary(log, args.stage, emit)
    return 1 if log.failed else 0


def main() -> None:
    raise SystemExit(asyncio.run(run_check(sys.argv)))


if __name__ == "__main__":
    main()
