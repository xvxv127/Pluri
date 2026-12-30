"""Connect-flow testnet script. No network, no .env.local, and no real key."""

from __future__ import annotations

import ast
import importlib.util
import socket
import sys
from pathlib import Path

import httpx
import pytest
from eth_account import Account
from pydantic import SecretStr

from pluri_api.settings import HyperliquidTestnetSecrets

_API_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT = _API_ROOT / "scripts" / "check_connect_flow_testnet.py"
_SRC = _API_ROOT / "src" / "pluri_api"


def _script():
    spec = importlib.util.spec_from_file_location("check_connect_flow_testnet", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _settings() -> HyperliquidTestnetSecrets:
    agent = Account.create()
    master = Account.create()
    key = "0x" + agent.key.hex().removeprefix("0x")
    return HyperliquidTestnetSecrets(
        _env_file=None,
        hl_testnet_master_address=master.address,
        hl_testnet_agent_address=agent.address,
        hl_testnet_agent_private_key=SecretStr(key),
    )


def test_sanitizer_masks_key_shaped_text() -> None:
    module = _script()
    shaped = "0x" + ("ab" * 32)
    assert module.redact_exchange_text(shaped) == "<redacted>"
    assert module.redact_exchange_text("oid 1234567") == "oid <redacted>"


def test_allowlist_is_the_testnet_info_url_only() -> None:
    module = _script()
    assert module.ALLOWED_URLS == frozenset({"https://api.hyperliquid-testnet.xyz/info"})
    with pytest.raises(SystemExit, match="not allowlisted"):
        module.require_allowed("https://api.hyperliquid.xyz/info")
    with pytest.raises(SystemExit, match="not allowlisted"):
        module.require_allowed("https://api.hyperliquid.xyz/exchange")
    with pytest.raises(SystemExit, match="not allowlisted"):
        module.refuse_exchange_url("https://api.hyperliquid-testnet.xyz/exchange")


@pytest.mark.asyncio
async def test_transport_guard_refuses_mainnet_and_exchange_url() -> None:
    module = _script()

    async def boom(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("network call")

    info = module.GuardedTransport(httpx.MockTransport(boom), allow_info=True)
    exchange = module.GuardedTransport(httpx.MockTransport(boom), allow_info=False)
    with pytest.raises(SystemExit, match="not allowlisted"):
        await info.handle_async_request(
            httpx.Request("POST", "https://api.hyperliquid.xyz/info")
        )
    with pytest.raises(SystemExit, match="not allowlisted"):
        await info.handle_async_request(
            httpx.Request("POST", "https://api.hyperliquid-testnet.xyz/exchange")
        )
    with pytest.raises(SystemExit, match="not allowlisted"):
        await exchange.handle_async_request(
            httpx.Request("POST", "https://api.hyperliquid-testnet.xyz/info")
        )
    with pytest.raises(SystemExit, match="not allowlisted"):
        await exchange.handle_async_request(
            httpx.Request("POST", "https://api.hyperliquid-testnet.xyz/exchange")
        )


@pytest.mark.asyncio
async def test_dry_run_prints_no_secrets_and_makes_no_network_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _script()
    settings = _settings()

    def blocked(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("network call")

    monkeypatch.setattr(socket, "create_connection", blocked)
    monkeypatch.setattr(socket.socket, "connect", blocked)
    lines: list[str] = []
    code = await module.run_check(
        ["check_connect_flow_testnet.py"],
        output=lines.append,
        settings=settings,
    )
    text = "\n".join(lines)
    assert code == 0
    assert "settings loaded: yes" in text
    assert "network: not used (dry run)" in text
    key = settings.hl_testnet_agent_private_key.get_secret_value()
    assert key not in text
    assert key.removeprefix("0x") not in text
    assert settings.hl_testnet_master_address not in text
    assert settings.hl_testnet_agent_address not in text
    assert "0x" not in text


def test_script_module_is_not_imported_by_the_application() -> None:
    needle = "check_connect_flow_testnet"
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
