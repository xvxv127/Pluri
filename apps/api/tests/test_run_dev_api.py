"""Local dev API script. No network, no .env, no real server."""

from __future__ import annotations

import ast
import copy
import importlib.util
import json
import socket
import sys
from datetime import UTC, datetime
from decimal import Decimal
from email.utils import format_datetime
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from tests.exchanges.hyperliquid.fixture_info import load_json
from tests.test_credentials_support import agent_key, master_address

from pluri_api.config import Settings
from pluri_api.credentials.connect_service import ConnectRequest, ConnectService
from pluri_api.domain.enums import OrderSide, OrderType, TimeInForce
from pluri_api.engine.enums import LegStatus
from pluri_api.orders.plan import OrderRequestDraft

_API_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT = _API_ROOT / "scripts" / "run_dev_api.py"
_SRC = _API_ROOT / "src" / "pluri_api"


def _script():
    spec = importlib.util.spec_from_file_location("run_dev_api", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _fake_env(**overrides: str) -> dict[str, str]:
    suffix = "example.supabase.co"
    values = {
        "PLURI_DEV_COMPOSITION": "true",
        "ENVIRONMENT": "test",
        "PLURI_SUPABASE_ISSUER": f"https://{suffix}/auth/v1",
        "PLURI_SUPABASE_JWKS_URL": f"https://{suffix}/auth/v1/.well-known/jwks.json",
    }
    values.update(overrides)
    return values


def _settings(env: dict[str, str]) -> Settings:
    return Settings(
        _env_file=None,
        environment="test" if env.get("ENVIRONMENT") != "production" else "production",
        pluri_supabase_issuer=env["PLURI_SUPABASE_ISSUER"],
        pluri_supabase_jwks_url=env["PLURI_SUPABASE_JWKS_URL"],
        pluri_connect_enabled=True,
    )


def _run(
    argv: list[str],
    env: dict[str, str] | None = None,
    **kwargs: object,
) -> tuple[int, list[str]]:
    module = _script()
    lines: list[str] = []
    chosen = _fake_env() if env is None else env
    code = module.run_dev_api(
        argv,
        environ=chosen,
        output=lines.append,
        settings=_settings(chosen) if "PLURI_SUPABASE_ISSUER" in chosen else None,
        **kwargs,
    )
    return code, lines


def test_refuses_without_dev_composition_flag() -> None:
    env = _fake_env()
    del env["PLURI_DEV_COMPOSITION"]
    code, lines = _run(["run_dev_api.py", "--check"], env)
    assert code == 1
    assert lines == ["dev composition is not enabled"]


def _assert_placeholder_refusal(env: dict[str, str]) -> None:
    code, lines = _run(["run_dev_api.py", "--check"], env)
    text = "\n".join(lines)
    assert code == 1
    assert lines == ["supabase settings look like placeholders"]
    for value in env.values():
        if value not in {"true", "test"}:
            assert value not in text


def test_refuses_http_supabase_urls() -> None:
    suffix = "example.supabase.co"
    env = _fake_env(
        PLURI_SUPABASE_ISSUER=f"http://{suffix}/auth/v1",
        PLURI_SUPABASE_JWKS_URL=f"http://{suffix}/auth/v1/.well-known/jwks.json",
    )
    _assert_placeholder_refusal(env)


def test_refuses_placeholder_text_in_issuer() -> None:
    marker = "YOUR-PROJECT-REF"
    env = _fake_env(
        PLURI_SUPABASE_ISSUER=f"https://{marker}.supabase.co/auth/v1",
    )
    _assert_placeholder_refusal(env)


def test_refuses_placeholder_text_in_jwks_url() -> None:
    marker = "placeholder"
    env = _fake_env(
        PLURI_SUPABASE_JWKS_URL=(
            f"https://example.supabase.co/{marker}/jwks.json"
        ),
    )
    _assert_placeholder_refusal(env)


def test_refuses_supabase_url_with_empty_host() -> None:
    env = _fake_env(
        PLURI_SUPABASE_ISSUER="https:///auth/v1",
        PLURI_SUPABASE_JWKS_URL="https:///auth/v1/.well-known/jwks.json",
    )
    _assert_placeholder_refusal(env)


def test_refuses_when_environment_is_production() -> None:
    env = _fake_env(ENVIRONMENT="production")
    code, lines = _run(["run_dev_api.py", "--check"], env)
    assert code == 1
    assert lines == ["refusing to run in production"]


def test_refuses_a_non_local_host() -> None:
    module = _script()
    with pytest.raises(SystemExit, match="127.0.0.1"):
        module.require_bind_host("0.0.0.0")
    code, lines = _run(["run_dev_api.py", "--host", "0.0.0.0", "--check"])
    assert code == 1
    assert lines == ["refusing to bind a host that is not 127.0.0.1"]


def test_check_builds_ok_and_prints_no_env_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _fake_env()

    def blocked(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("network call")

    monkeypatch.setattr(socket, "create_connection", blocked)
    monkeypatch.setattr(socket.socket, "connect", blocked)
    started = {"called": False}

    def no_server(*_args: object, **_kwargs: object) -> None:
        started["called"] = True
        raise AssertionError("server started")

    code, lines = _run(
        ["run_dev_api.py", "--check"],
        env,
        serve_fn=no_server,
    )
    text = "\n".join(lines)
    assert code == 0
    assert lines == ["dev composition ok"]
    assert started["called"] is False
    for value in env.values():
        assert value not in text


def test_built_app_has_connect_and_list_routes() -> None:
    module = _script()
    env = _fake_env()
    composition = module.build_composition(_settings(env))
    paths = composition.app.openapi()["paths"]
    assert "post" in paths["/v1/accounts/connect"]
    assert "get" in paths["/v1/accounts"]
    disconnect_paths = [
        path for path in paths if path.endswith("/disconnect")
    ]
    assert disconnect_paths
    assert "post" in paths[disconnect_paths[0]]
    client = TestClient(composition.app)
    connect = client.post("/v1/accounts/connect")
    listing = client.get("/v1/accounts")
    disconnect = client.post(
        "/v1/accounts/00000000-0000-4000-8000-000000000001/disconnect"
    )
    markets = client.get("/v1/markets")
    preview = client.post("/v1/orders/preview")
    submit = client.post("/v1/orders")
    status = client.get("/v1/orders/00000000-0000-4000-8000-000000000001")
    assert connect.status_code == 401
    assert listing.status_code == 401
    assert disconnect.status_code == 401
    assert markets.status_code == 401
    assert preview.status_code == 401
    assert submit.status_code == 401
    assert status.status_code == 401
    assert "get" in paths["/v1/markets"]
    assert "post" in paths["/v1/orders/preview"]
    assert "post" in paths["/v1/orders"]
    assert "get" in paths["/v1/orders/{request_id}"]


@pytest.mark.asyncio
async def test_background_job_transport_refuses_exchange_and_non_testnet() -> None:
    module = _script()

    async def boom(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("network call")

    env = _fake_env()
    composition = module.build_composition(
        _settings(env),
        info_inner=httpx.MockTransport(boom),
        exchange_inner=httpx.MockTransport(boom),
    )
    with pytest.raises(SystemExit, match="not allowlisted"):
        await composition.info_transport.handle_async_request(
            httpx.Request("POST", "https://api.hyperliquid-testnet.xyz/exchange")
        )
    with pytest.raises(SystemExit, match="not allowlisted"):
        await composition.info_transport.handle_async_request(
            httpx.Request("POST", "https://api.hyperliquid.xyz/info")
        )
    with pytest.raises(SystemExit, match="not allowlisted"):
        await composition.exchange_transport.handle_async_request(
            httpx.Request("POST", "https://api.hyperliquid-testnet.xyz/exchange")
        )


def test_script_module_is_not_imported_by_the_application() -> None:
    needle = "run_dev_api"
    for path in _SRC.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert needle not in alias.name
            if isinstance(node, ast.ImportFrom) and node.module is not None:
                assert needle not in node.module
        assert needle not in path.read_text(encoding="utf-8")


def test_script_source_has_no_private_key() -> None:
    text = _SCRIPT.read_text(encoding="utf-8")
    assert "0x" + ("ab" * 32) not in text
    assert "access_log=False" in text
    assert 'log_level="warning"' in text
    assert 'HOST = "127.0.0.1"' in text


_TESTNET_EXCHANGE = "https://api.hyperliquid-testnet.xyz/exchange"
_TESTNET_INFO = "https://api.hyperliquid-testnet.xyz/info"
_MAINNET_EXCHANGE = "https://api.hyperliquid.xyz/exchange"


class _CountingInner(httpx.AsyncBaseTransport):
    def __init__(self, handler):
        self.calls = 0
        self._handler = handler

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        return await self._handler(request)

    async def aclose(self) -> None:
        return None


async def _ok(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={})


@pytest.mark.asyncio
async def test_without_trading_has_no_runner_and_refuses_exchange() -> None:
    module = _script()
    inner = _CountingInner(_ok)
    env = _fake_env()
    composition = module.build_composition(
        _settings(env),
        info_inner=httpx.MockTransport(_ok),
        exchange_inner=inner,
        trading=module.trading_enabled(env),
    )
    assert composition.runner is None
    assert composition.executor is None
    with pytest.raises(SystemExit, match="not allowlisted"):
        await composition.exchange_transport.handle_async_request(
            httpx.Request("POST", _TESTNET_EXCHANGE)
        )
    assert inner.calls == 0


@pytest.mark.asyncio
async def test_trading_exchange_guard_allows_only_testnet_exchange_post() -> None:
    module = _script()
    inner = _CountingInner(_ok)
    composition = module.build_composition(
        _settings(_fake_env()),
        info_inner=httpx.MockTransport(_ok),
        exchange_inner=inner,
        trading=True,
    )
    assert composition.runner is not None
    assert composition.executor is not None
    response = await composition.exchange_transport.handle_async_request(
        httpx.Request("POST", _TESTNET_EXCHANGE)
    )
    assert response.status_code == 200
    assert inner.calls == 1

    refused = [
        httpx.Request("POST", _MAINNET_EXCHANGE),
        httpx.Request("GET", _TESTNET_EXCHANGE),
        httpx.Request("POST", _TESTNET_INFO),
        httpx.Request("POST", "https://example.invalid/exchange"),
    ]
    for request in refused:
        with pytest.raises(SystemExit, match="not allowlisted") as caught:
            await composition.exchange_transport.handle_async_request(request)
        assert str(request.url) not in str(caught.value)
    assert inner.calls == 1

    async def redirect(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "https://example.invalid/"})

    redirect_inner = _CountingInner(redirect)
    redirect_guard = module.TestnetTradingTransport(redirect_inner)
    with pytest.raises(SystemExit, match="not allowlisted") as caught:
        await redirect_guard.handle_async_request(
            httpx.Request("POST", _TESTNET_EXCHANGE)
        )
    assert _TESTNET_EXCHANGE not in str(caught.value)
    assert redirect_inner.calls == 1

    with pytest.raises(SystemExit, match="not allowlisted"):
        await composition.info_transport.handle_async_request(
            httpx.Request("POST", _TESTNET_EXCHANGE)
        )


def test_check_with_trading_prints_both_lines_and_no_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _fake_env(PLURI_DEV_TRADING="true")

    def blocked(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("network call")

    monkeypatch.setattr(socket, "create_connection", blocked)
    monkeypatch.setattr(socket.socket, "connect", blocked)
    started = {"called": False}

    def no_server(*_args: object, **_kwargs: object) -> None:
        started["called"] = True
        raise AssertionError("server started")

    code, lines = _run(
        ["run_dev_api.py", "--check"],
        env,
        serve_fn=no_server,
    )
    text = "\n".join(lines)
    assert code == 0
    assert lines == ["dev composition ok", "dev trading composition ok"]
    assert started["called"] is False
    for value in env.values():
        assert value not in text


def test_refuses_trading_when_environment_is_production() -> None:
    env = _fake_env(ENVIRONMENT="production", PLURI_DEV_TRADING="true")
    code, lines = _run(["run_dev_api.py", "--check"], env)
    assert code == 1
    assert lines == ["refusing to run in production"]


def _aligned_meta_and_ctxs() -> object:
    payload = load_json("testnet/meta_and_asset_ctxs.json")
    mids = load_json("testnet/all_mids.json")
    assert isinstance(payload, list) and isinstance(mids, dict)
    copied = copy.deepcopy(payload)
    universe = copied[0]["universe"]
    ctxs = copied[1]
    for index, item in enumerate(universe):
        name = item.get("name")
        if isinstance(name, str) and name in mids and isinstance(ctxs[index], dict):
            ctxs[index]["oraclePx"] = mids[name]
            ctxs[index]["midPx"] = mids[name]
    return copied


def _filled_reply(size: str, cloid: str) -> dict[str, object]:
    return {
        "status": "ok",
        "response": {
            "type": "order",
            "data": {
                "statuses": [
                    {
                        "filled": {
                            "oid": 11,
                            "totalSz": size,
                            "avgPx": "46027.5",
                            "cloid": cloid,
                        }
                    }
                ]
            },
        },
    }


@pytest.mark.asyncio
async def test_trading_runner_sends_one_stored_order() -> None:
    module = _script()
    exchange_posts = {"count": 0}
    date_header = format_datetime(datetime.now(UTC), usegmt=True)
    meta = load_json("testnet/meta.json")
    mids = load_json("testnet/all_mids.json")
    meta_ctxs = _aligned_meta_and_ctxs()
    abstraction = load_json("testnet_account/userAbstraction.json")
    clearinghouse = load_json("testnet_account/clearinghouseState.json")
    open_orders = load_json("testnet_account/frontendOpenOrders.json")

    async def info_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        kind = body.get("type")
        payload: object
        if kind == "meta":
            payload = meta
        elif kind == "allMids":
            payload = mids
        elif kind == "metaAndAssetCtxs":
            payload = meta_ctxs
        elif kind == "userAbstraction":
            payload = abstraction
        elif kind == "clearinghouseState":
            payload = clearinghouse
        elif kind == "frontendOpenOrders":
            payload = open_orders
        else:
            raise AssertionError(kind)
        return httpx.Response(
            200,
            json=payload,
            headers={"Date": date_header},
        )

    async def exchange_handler(request: httpx.Request) -> httpx.Response:
        exchange_posts["count"] += 1
        body = json.loads(request.content.decode("utf-8"))
        action = body.get("action")
        size = "0"
        cloid = ""
        if isinstance(action, dict):
            orders = action.get("orders")
            if isinstance(orders, list) and orders and isinstance(orders[0], dict):
                raw_size = orders[0].get("s")
                raw_cloid = orders[0].get("c")
                if isinstance(raw_size, str):
                    size = raw_size
                if isinstance(raw_cloid, str):
                    cloid = raw_cloid
        return httpx.Response(200, json=_filled_reply(size, cloid))

    env = _fake_env()
    composition = module.build_composition(
        _settings(env),
        info_inner=httpx.MockTransport(info_handler),
        exchange_inner=httpx.MockTransport(exchange_handler),
        trading=True,
    )
    assert composition.runner is not None
    connect = ConnectService(
        composition.store, composition.cipher, module.now_ms, uuid4
    )
    stored = await connect.connect(
        "user-one",
        ConnectRequest.model_validate(
            {
                "exchange_code": "hyperliquid",
                "environment": "testnet",
                "master_address": master_address(),
                "agent_private_key": SecretStr(agent_key()),
            }
        ),
    )
    await composition.store.activate(stored.credential_id, None, module.now_ms())
    request_id = uuid4()
    submitted = await composition.order_submitter.submit(
        "user-one",
        request_id,
        OrderRequestDraft(
            symbol="BTC",
            side=OrderSide.BUY,
            order_type=OrderType.MARKET,
            notional_usd=Decimal("20"),
            limit_price=None,
            time_in_force=TimeInForce.IOC,
            max_slippage_bps=100,
            account_ids=(stored.account_id,),
        ),
    )
    assert submitted.created is True
    _record, action = await composition.engine_repo.get_action("user-one", request_id)
    assert action.legs[0].status is LegStatus.PENDING
    await composition.runner.run_once()
    _record, after = await composition.engine_repo.get_action("user-one", request_id)
    assert after.legs[0].status is not LegStatus.PENDING
    assert exchange_posts["count"] == 1
    if composition.session_provider is not None:
        await composition.session_provider.aclose()
