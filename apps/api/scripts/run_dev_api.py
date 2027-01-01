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
from pluri_api.credentials.session_provider import HyperliquidRuntimeFactory  # noqa: E402
from pluri_api.engine.memory_repository import InMemoryEngineRepository  # noqa: E402
from pluri_api.exchanges.hyperliquid.info_client import (  # noqa: E402
    HyperliquidInfoClient,
    HyperliquidNetwork,
)
from pluri_api.main import ConnectRouteConfigError, create_app  # noqa: E402
from pluri_api.markets.service import MarketDataService  # noqa: E402
from pluri_api.orders.service import OrderPlanner, OrderSubmitter  # noqa: E402

Output = Callable[[object], None]
HOST = "127.0.0.1"
DEFAULT_PORT = 8000
PENDING_INTERVAL_S = 5.0
_BANNER = "DEV API (testnet only, in-memory, vanishes on stop)"
_CHECK_OK = "dev composition ok"
_REFUSE_COMPOSITION = "dev composition is not enabled"
_REFUSE_PRODUCTION = "refusing to run in production"
_REFUSE_AUTH = "supabase settings are missing"
_REFUSE_PLACEHOLDER = "supabase settings look like placeholders"
_REFUSE_HOST = "refusing to bind a host that is not 127.0.0.1"
_FAILED = "dev api failed"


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


@dataclass
class DevComposition:
    app: FastAPI
    store: InMemoryCredentialStore
    jobs: CredentialJobs
    factory: HyperliquidRuntimeFactory
    info_transport: httpx.AsyncBaseTransport
    exchange_transport: httpx.AsyncBaseTransport


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def parse_args(argv: list[str]) -> argparse.Namespace:
    if any(item == "--host" or item.startswith("--host=") for item in argv[1:]):
        raise SystemExit(_REFUSE_HOST)
    parser = argparse.ArgumentParser(add_help=True)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    return parser.parse_args(argv[1:])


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
) -> tuple[HyperliquidRuntimeFactory, httpx.AsyncBaseTransport, httpx.AsyncBaseTransport]:
    _FLOW.require_testnet_network(_FLOW.HyperliquidNetwork.TESTNET)
    info = _FLOW.GuardedTransport(
        info_inner if info_inner is not None else httpx.AsyncHTTPTransport(),
        allow_info=True,
    )
    exchange = _FLOW.GuardedTransport(
        exchange_inner if exchange_inner is not None else httpx.AsyncHTTPTransport(),
        allow_info=False,
    )
    factory = HyperliquidRuntimeFactory(
        info_transport=info,
        exchange_transport=exchange,
        clock_ms=now_ms,
    )
    return factory, info, exchange


def build_composition(
    settings: Settings | None = None,
    *,
    info_inner: httpx.AsyncBaseTransport | None = None,
    exchange_inner: httpx.AsyncBaseTransport | None = None,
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
    )
    activator = PendingCredentialActivator(store, opener, factory, now_ms)
    jobs = CredentialJobs(store, activator, InMemoryNoticeSink(), now_ms)
    info_http = httpx.AsyncClient(
        timeout=10.0,
        follow_redirects=False,
        transport=info,
    )
    market_data = MarketDataService(
        HyperliquidInfoClient(HyperliquidNetwork.TESTNET, info_http)
    )
    order_planner = OrderPlanner(market_data, store, now_ms)
    order_submitter = OrderSubmitter(
        order_planner, InMemoryEngineRepository(), now_ms, uuid4
    )
    app = create_app(
        loaded,
        connect_service=connect,
        account_list_reader=store,
        account_disconnector=disconnector,
        market_data=market_data,
        order_planner=order_planner,
        order_submitter=order_submitter,
    )
    return DevComposition(
        app=app,
        store=store,
        jobs=jobs,
        factory=factory,
        info_transport=info,
        exchange_transport=exchange,
    )


async def serve(composition: DevComposition, port: int) -> None:
    require_bind_host(HOST)
    stop = asyncio.Event()

    async def pending_job() -> None:
        await composition.jobs.run_pending_once()

    runner = asyncio.create_task(
        PeriodicRunner().run_forever(pending_job, PENDING_INTERVAL_S, stop)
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
        runner.cancel()
        try:
            await runner
        except asyncio.CancelledError:
            pass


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
        composition = build_composition(
            settings,
            info_inner=info_inner,
            exchange_inner=exchange_inner,
        )
        if args.check:
            emit(_CHECK_OK)
            return 0
        emit(_BANNER)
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
