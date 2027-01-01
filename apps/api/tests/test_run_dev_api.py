"""Local dev API script. No network, no .env, no real server."""

from __future__ import annotations

import ast
import importlib.util
import socket
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from pluri_api.config import Settings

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
