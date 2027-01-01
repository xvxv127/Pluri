"""Hand-run local dev API. Testnet only. In-memory. CI never runs this.

The application never imports this. It never ships in the image. Keys,
addresses, tokens, ids, payloads, and exception texts are never printed.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import os
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

_API_ROOT = Path(__file__).resolve().parents[1]
_SRC = _API_ROOT / "src"
_FLOW_SCRIPT = Path(__file__).resolve().parent / "check_connect_flow_testnet.py"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import httpx  # noqa: E402
import uvicorn  # noqa: E402
from fastapi import FastAPI  # noqa: E402

from pluri_api.auth.settings import AuthSettingsError  # noqa: E402
from pluri_api.config import Settings  # noqa: E402
from pluri_api.credentials.account_service import AccountDisconnector  # noqa: E402
from pluri_api.credentials.activation import PendingCredentialActivator  # noqa: E402
from pluri_api.credentials.connect_service import ConnectService  # noqa: E402
from pluri_api.credentials.envelope import EnvelopeCipher, EnvelopeOpener  # noqa: E402
from pluri_api.credentials.fake_key_service import (  # noqa: E402
    FakeKeyService,
    KeyServiceRole,
)
from pluri_api.credentials.jobs import CredentialJobs, PeriodicRunner  # noqa: E402
from pluri_api.credentials.memory_store import InMemoryCredentialStore  # noqa: E402
from pluri_api.credentials.notices import InMemoryNoticeSink  # noqa: E402
from pluri_api.credentials.session_provider import (  # noqa: E402
    CredentialSessionProvider,
    HyperliquidRuntimeFactory,
)
from pluri_api.engine.executor import Executor  # noqa: E402
from pluri_api.engine.guardrails import (  # noqa: E402
    GuardrailPreflightChecker,
    GuardrailPreSendChecker,
)
from pluri_api.engine.memory_repository import InMemoryEngineRepository  # noqa: E402
from pluri_api.engine.models import Leg  # noqa: E402
from pluri_api.engine.pause import StorePauseGate  # noqa: E402
from pluri_api.engine.presend import (  # noqa: E402
    CancelAllPreSendChecker,
    CancelPreSendChecker,
    ClosePreSendChecker,
    PreSendResult,
    SetLeverageChecker,
)
from pluri_api.engine.recovery import RecoveryJob  # noqa: E402
from pluri_api.engine.runner import ActionRunner  # noqa: E402
from pluri_api.engine.specs import LegSpec  # noqa: E402
from pluri_api.engine.tracking import FillTracker, TrackingConfig  # noqa: E402
from pluri_api.exchanges.hyperliquid.exchange_client import (  # noqa: E402
    TESTNET_EXCHANGE_URL,
)
from pluri_api.exchanges.hyperliquid.info_client import (  # noqa: E402
    HyperliquidInfoClient,
    HyperliquidNetwork,
)
from pluri_api.exchanges.hyperliquid.reference_price import (  # noqa: E402
    HyperliquidReferencePriceSource,
)
from pluri_api.exchanges.session import AdapterSession  # noqa: E402
from pluri_api.main import ConnectRouteConfigError, create_app  # noqa: E402
from pluri_api.markets.service import MarketDataService  # noqa: E402
from pluri_api.orders.service import OrderPlanner, OrderSubmitter  # noqa: E402
from pluri_api.pause_store import MemoryPauseStore  # noqa: E402

Output = Callable[[object], None]
HOST = "127.0.0.1"
DEFAULT_PORT = 8000
PENDING_INTERVAL_S = 5.0
RUNNER_INTERVAL_S = 2.0
RECOVERY_INTERVAL_S = 5.0
TRACKING_INTERVAL_S = 5.0
_BANNER = "DEV API (testnet only, in-memory, vanishes on stop)"
_TRADING_BANNER = "TESTNET TRADING ENABLED (real testnet orders, no real money)"
_CHECK_OK = "dev composition ok"
_CHECK_TRADING_OK = "dev trading composition ok"
_REFUSE_COMPOSITION = "dev composition is not enabled"
_REFUSE_PRODUCTION = "refusing to run in production"
_REFUSE_AUTH = "supabase settings are missing"
_REFUSE_PLACEHOLDER = "supabase settings look like placeholders"
_REFUSE_HOST = "refusing to bind a host that is not 127.0.0.1"
_REFUSE_URL = "refusing to run against a URL that is not allowlisted"
_FAILED = "dev api failed"
_EXCHANGE_PARTS = urlparse(TESTNET_EXCHANGE_URL)


def _load_flow() -> Any:
    spec = importlib.util.spec_from_file_location(
        "check_connect_flow_testnet",
        _FLOW_SCRIPT,
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("flow script missing")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_FLOW = _load_flow()


def _refuse_url() -> None:
    raise SystemExit(_REFUSE_URL)


class TestnetTradingTransport(httpx.AsyncBaseTransport):
    """Allow only POST to the testnet exchange URL. Refuse everything else."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self._inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if request.method != "POST":
            _refuse_url()
        if url.scheme != _EXCHANGE_PARTS.scheme:
            _refuse_url()
        if url.host != _EXCHANGE_PARTS.hostname:
            _refuse_url()
        if url.path != _EXCHANGE_PARTS.path:
            _refuse_url()
        if url.query != b"":
            _refuse_url()
        if url.username or url.password:
            _refuse_url()
        response = await self._inner.handle_async_request(request)
        if response.is_redirect:
            _refuse_url()
        return response

    async def aclose(self) -> None:
        await self._inner.aclose()


class WallClock:
    def now_ms(self) -> int:
        return int(time.time() * 1000)


class AsyncioSleeper:
    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


class _SessionOpenChecker:
    """Bind the live-check OPEN guardrails to the adapter opened for this session."""

    def __init__(
        self,
        prices: HyperliquidReferencePriceSource,
        repo: InMemoryEngineRepository,
    ) -> None:
        self._prices = prices
        self._repo = repo

    async def check(
        self,
        leg: Leg,
        spec: LegSpec,
        session: AdapterSession,
        adapter: object,
    ) -> PreSendResult:
        checker = GuardrailPreSendChecker(
            GuardrailPreflightChecker(
                self._prices,
                adapter,  # type: ignore[arg-type]
                open_orders=adapter,  # type: ignore[arg-type]
                instruments=adapter,  # type: ignore[arg-type]
                inflight=self._repo,
            )
        )
        return await checker.check(leg, spec, session, adapter)


@dataclass
class DevComposition:
    app: FastAPI
    store: InMemoryCredentialStore
    jobs: CredentialJobs
    factory: HyperliquidRuntimeFactory
    info_transport: httpx.AsyncBaseTransport
    exchange_transport: httpx.AsyncBaseTransport
    cipher: EnvelopeCipher
    engine_repo: InMemoryEngineRepository
    order_submitter: OrderSubmitter
    trading: bool = False
    session_provider: CredentialSessionProvider | None = None
    executor: Executor | None = None
    runner: ActionRunner | None = None
    recovery: RecoveryJob | None = None
    tracker: FillTracker | None = None


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def parse_args(argv: list[str]) -> argparse.Namespace:
    if any(item == "--host" or item.startswith("--host=") for item in argv[1:]):
        raise SystemExit(_REFUSE_HOST)
    parser = argparse.ArgumentParser(add_help=True)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    return parser.parse_args(argv[1:])


def trading_enabled(environ: Mapping[str, str]) -> bool:
    return environ.get("PLURI_DEV_TRADING") == "true"


def require_ready(environ: Mapping[str, str]) -> None:
    if environ.get("PLURI_DEV_COMPOSITION") != "true":
        raise SystemExit(_REFUSE_COMPOSITION)
    if environ.get("ENVIRONMENT") == "production":
        raise SystemExit(_REFUSE_PRODUCTION)
    issuer = environ.get("PLURI_SUPABASE_ISSUER", "")
    jwks = environ.get("PLURI_SUPABASE_JWKS_URL", "")
    if issuer.strip() == "" or jwks.strip() == "":
        raise SystemExit(_REFUSE_AUTH)
    if not _usable_supabase_url(issuer) or not _usable_supabase_url(jwks):
        raise SystemExit(_REFUSE_PLACEHOLDER)


def _usable_supabase_url(value: str) -> bool:
    lowered = value.lower()
    if "your-project-ref" in lowered or "placeholder" in lowered:
        return False
    parsed = urlparse(value)
    if parsed.scheme != "https":
        return False
    host = parsed.hostname
    return isinstance(host, str) and host != ""


def require_bind_host(host: str) -> None:
    if host != HOST:
        raise SystemExit(_REFUSE_HOST)


def load_settings() -> Settings:
    settings = Settings(_env_file=None, pluri_connect_enabled=True)
    if settings.environment == "production":
        raise SystemExit(_REFUSE_PRODUCTION)
    return settings


def build_runtime_factory(
    *,
    info_inner: httpx.AsyncBaseTransport | None = None,
    exchange_inner: httpx.AsyncBaseTransport | None = None,
    trading: bool = False,
) -> tuple[HyperliquidRuntimeFactory, httpx.AsyncBaseTransport, httpx.AsyncBaseTransport]:
    _FLOW.require_testnet_network(_FLOW.HyperliquidNetwork.TESTNET)
    info = _FLOW.GuardedTransport(
        info_inner if info_inner is not None else httpx.AsyncHTTPTransport(),
        allow_info=True,
    )
    inner_exchange = (
        exchange_inner if exchange_inner is not None else httpx.AsyncHTTPTransport()
    )
    if trading:
        exchange: httpx.AsyncBaseTransport = TestnetTradingTransport(inner_exchange)
    else:
        exchange = _FLOW.GuardedTransport(inner_exchange, allow_info=False)
    factory = HyperliquidRuntimeFactory(
        info_transport=info,
        exchange_transport=exchange,
        clock_ms=now_ms,
    )
    return factory, info, exchange


def _build_trading(
    *,
    store: InMemoryCredentialStore,
    opener: EnvelopeOpener,
    factory: HyperliquidRuntimeFactory,
    info: HyperliquidInfoClient,
    engine_repo: InMemoryEngineRepository,
) -> tuple[
    CredentialSessionProvider,
    Executor,
    ActionRunner,
    RecoveryJob,
    FillTracker,
]:
    # Dev exception to the prod split: this process unwraps with the WORKER
    # key handle on the same in-memory store the API uses.
    provider = CredentialSessionProvider(store, opener, factory, now_ms)
    clock = WallClock()
    sleeper = AsyncioSleeper()
    prices = HyperliquidReferencePriceSource(info)
    executor = Executor(
        engine_repo,
        provider,
        clock,
        sleeper,
        presend_checker=ClosePreSendChecker(),
        cancel_checker=CancelPreSendChecker(),
        cancel_all_checker=CancelAllPreSendChecker(),
        leverage_checker=SetLeverageChecker(),
        pause_gate=StorePauseGate(MemoryPauseStore()),
        open_checker=_SessionOpenChecker(prices, engine_repo),
    )
    runner = ActionRunner(engine_repo, executor, clock.now_ms)
    recovery = RecoveryJob(engine_repo, provider, clock, sleeper)
    tracker = FillTracker(
        engine_repo,
        provider,
        clock,
        sleeper,
        TrackingConfig(min_interval_s=0),
    )
    return provider, executor, runner, recovery, tracker


def build_composition(
    settings: Settings | None = None,
    *,
    info_inner: httpx.AsyncBaseTransport | None = None,
    exchange_inner: httpx.AsyncBaseTransport | None = None,
    trading: bool = False,
) -> DevComposition:
    loaded = load_settings() if settings is None else settings
    if not loaded.pluri_connect_enabled:
        loaded = loaded.model_copy(update={"pluri_connect_enabled": True})
    store = InMemoryCredentialStore()
    keys = FakeKeyService()
    cipher = EnvelopeCipher(keys.handle(KeyServiceRole.API))
    opener = EnvelopeOpener(keys.handle(KeyServiceRole.WORKER))
    connect = ConnectService(store, cipher, now_ms, uuid4)
    disconnector = AccountDisconnector(store, now_ms)
    factory, info, exchange = build_runtime_factory(
        info_inner=info_inner,
        exchange_inner=exchange_inner,
        trading=trading,
    )
    activator = PendingCredentialActivator(store, opener, factory, now_ms)
    jobs = CredentialJobs(store, activator, InMemoryNoticeSink(), now_ms)
    info_http = httpx.AsyncClient(
        timeout=10.0,
        follow_redirects=False,
        transport=info,
    )
    info_client = HyperliquidInfoClient(HyperliquidNetwork.TESTNET, info_http)
    market_data = MarketDataService(info_client)
    engine_repo = InMemoryEngineRepository()
    order_planner = OrderPlanner(market_data, store, now_ms)
    order_submitter = OrderSubmitter(order_planner, engine_repo, now_ms, uuid4)
    app = create_app(
        loaded,
        connect_service=connect,
        account_list_reader=store,
        account_disconnector=disconnector,
        market_data=market_data,
        order_planner=order_planner,
        order_submitter=order_submitter,
    )
    provider = None
    executor = None
    runner = None
    recovery = None
    tracker = None
    if trading:
        provider, executor, runner, recovery, tracker = _build_trading(
            store=store,
            opener=opener,
            factory=factory,
            info=info_client,
            engine_repo=engine_repo,
        )
    return DevComposition(
        app=app,
        store=store,
        jobs=jobs,
        factory=factory,
        info_transport=info,
        exchange_transport=exchange,
        cipher=cipher,
        engine_repo=engine_repo,
        order_submitter=order_submitter,
        trading=trading,
        session_provider=provider,
        executor=executor,
        runner=runner,
        recovery=recovery,
        tracker=tracker,
    )


async def serve(composition: DevComposition, port: int) -> None:
    require_bind_host(HOST)
    stop = asyncio.Event()

    async def pending_job() -> None:
        await composition.jobs.run_pending_once()

    tasks = [
        asyncio.create_task(
            PeriodicRunner().run_forever(pending_job, PENDING_INTERVAL_S, stop)
        )
    ]
    if composition.runner is not None:
        runner = composition.runner

        async def order_job() -> None:
            await runner.run_once()

        tasks.append(
            asyncio.create_task(
                PeriodicRunner().run_forever(order_job, RUNNER_INTERVAL_S, stop)
            )
        )
    if composition.recovery is not None:
        recovery = composition.recovery

        async def recovery_job() -> None:
            await recovery.run_once()

        tasks.append(
            asyncio.create_task(
                PeriodicRunner().run_forever(recovery_job, RECOVERY_INTERVAL_S, stop)
            )
        )
    if composition.tracker is not None:
        tracker = composition.tracker

        async def tracking_job() -> None:
            await tracker.run_once()

        tasks.append(
            asyncio.create_task(
                PeriodicRunner().run_forever(tracking_job, TRACKING_INTERVAL_S, stop)
            )
        )
    config = uvicorn.Config(
        composition.app,
        host=HOST,
        port=port,
        log_level="warning",
        access_log=False,
    )
    server = uvicorn.Server(config)
    try:
        await server.serve()
    finally:
        stop.set()
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
        if composition.session_provider is not None:
            await composition.session_provider.aclose()


def run_dev_api(
    argv: list[str],
    *,
    environ: Mapping[str, str] | None = None,
    output: Output | None = None,
    settings: Settings | None = None,
    info_inner: httpx.AsyncBaseTransport | None = None,
    exchange_inner: httpx.AsyncBaseTransport | None = None,
    serve_fn: Callable[[DevComposition, int], Any] | None = None,
) -> int:
    emit = print if output is None else output
    env = os.environ if environ is None else environ
    try:
        args = parse_args(argv)
        require_bind_host(HOST)
        require_ready(env)
        trading = trading_enabled(env)
        composition = build_composition(
            settings,
            info_inner=info_inner,
            exchange_inner=exchange_inner,
            trading=trading,
        )
        if args.check:
            emit(_CHECK_OK)
            if trading:
                emit(_CHECK_TRADING_OK)
            return 0
        emit(_BANNER)
        if trading:
            emit(_TRADING_BANNER)
        emit(f"http://{HOST}:{args.port}")
        if serve_fn is None:
            asyncio.run(serve(composition, args.port))
        else:
            serve_fn(composition, args.port)
        return 0
    except SystemExit as stopped:
        message = stopped.code
        if isinstance(message, str) and message != "":
            emit(message)
            return 1
        raise
    except (AuthSettingsError, ConnectRouteConfigError):
        emit(_REFUSE_AUTH)
        return 1
    except Exception:
        emit(_FAILED)
        return 1


def main() -> None:
    raise SystemExit(run_dev_api(sys.argv))


if __name__ == "__main__":
    main()
