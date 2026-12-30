"""Connect-flow testnet script. No network, no .env.local, and no real key."""

from __future__ import annotations

import ast
import importlib.util
import re
import socket
import sys
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pytest
from eth_account import Account
from pydantic import SecretStr

from pluri_api.domain.enums import ExchangeEnvironment
from pluri_api.domain.errors import ExchangeDown
from pluri_api.exchanges.hyperliquid.adapter import (
    AGENT_SECRET_NAME,
    AgentApproval,
    AgentApprovalOutcome,
)
from pluri_api.exchanges.session import AdapterSession
from pluri_api.settings import HyperliquidTestnetSecrets

_OX_HEX = re.compile(r"(?i)0x[0-9a-f]+")
_NOW = 1_700_000_000_000
_DAY_MS = 86_400_000
_UNTIL = _NOW + 20 * _DAY_MS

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


def _fresh_key() -> tuple[str, str]:
    account = Account.create()
    key = "0x" + account.key.hex().removeprefix("0x")
    return key, account.address


def _settings() -> HyperliquidTestnetSecrets:
    key, agent = _fresh_key()
    _master_key, master = _fresh_key()
    return HyperliquidTestnetSecrets(
        _env_file=None,
        hl_testnet_master_address=master,
        hl_testnet_agent_address=agent,
        hl_testnet_agent_private_key=SecretStr(key),
    )


def _assert_clean(text: str, settings: HyperliquidTestnetSecrets) -> None:
    key = settings.hl_testnet_agent_private_key.get_secret_value()
    assert key not in text
    assert key.removeprefix("0x") not in text
    assert settings.hl_testnet_master_address not in text
    assert settings.hl_testnet_agent_address not in text
    assert _OX_HEX.search(text) is None


@dataclass
class StubAdapter:
    approved_address: str
    valid_until_ms: int = _UNTIL
    listed: bool = True
    error: BaseException | None = None
    calls: int = 0

    async def check_agent_approval(self, session: AdapterSession) -> AgentApproval:
        self.calls += 1
        if self.error is not None:
            raise self.error
        secret = session.secrets.get(AGENT_SECRET_NAME)
        if not isinstance(secret, SecretStr):
            return AgentApproval(AgentApprovalOutcome.KEY_UNUSABLE)
        derived = Account.from_key(secret.get_secret_value()).address
        if self.listed and derived.lower() == self.approved_address.lower():
            return AgentApproval(AgentApprovalOutcome.APPROVED, self.valid_until_ms)
        return AgentApproval(AgentApprovalOutcome.NOT_LISTED)


@dataclass
class StubRuntime:
    adapter: StubAdapter
    closed: int = 0

    async def aclose(self) -> None:
        self.closed += 1


@dataclass
class StubFactory:
    adapter: StubAdapter
    runtimes: list[StubRuntime] = field(default_factory=list)

    async def build(
        self,
        exchange_code: str,
        environment: ExchangeEnvironment,
        external_account_ref: str,
    ) -> StubRuntime:
        del exchange_code, environment, external_account_ref
        runtime = StubRuntime(self.adapter)
        self.runtimes.append(runtime)
        return runtime


def _assert_closed(factory: StubFactory) -> None:
    assert factory.runtimes
    assert all(runtime.closed == 1 for runtime in factory.runtimes)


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


@pytest.mark.asyncio
async def test_full_success_prints_the_runbook_lines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _script()
    monkeypatch.setattr(module, "now_ms", lambda: _NOW)
    settings = _settings()
    factory = StubFactory(
        StubAdapter(approved_address=settings.hl_testnet_agent_address)
    )
    lines: list[str] = []
    code = await module.run_check(
        ["check_connect_flow_testnet.py", "--run"],
        output=lines.append,
        settings=settings,
        factory=factory,
    )
    assert code == 0
    assert lines == [
        "connect flow testnet check",
        "settings loaded: yes",
        "D not-approved: INVALIDATED AGENT_NOT_APPROVED",
        "A connect: PENDING",
        "A fingerprint length 8: yes",
        "B activate: ACTIVATED",
        "agent days left: 20",
        "agent valid until set: yes",
        "C duplicate: account_unavailable",
        "all stages as expected: yes",
    ]
    _assert_closed(factory)
    _assert_clean("\n".join(lines), settings)


@pytest.mark.asyncio
async def test_nothing_listed_invalidates_stage_b(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _script()
    monkeypatch.setattr(module, "now_ms", lambda: _NOW)
    settings = _settings()
    factory = StubFactory(
        StubAdapter(
            approved_address=settings.hl_testnet_agent_address,
            listed=False,
        )
    )
    lines: list[str] = []
    code = await module.run_check(
        ["check_connect_flow_testnet.py", "--run"],
        output=lines.append,
        settings=settings,
        factory=factory,
    )
    text = "\n".join(lines)
    assert code == 1
    assert "B activate: INVALIDATED AGENT_NOT_APPROVED" in lines
    assert lines[-1] == "all stages as expected: no"
    _assert_closed(factory)
    _assert_clean(text, settings)


@pytest.mark.asyncio
async def test_transient_adapter_error_retries_without_leaking_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _script()
    monkeypatch.setattr(module, "now_ms", lambda: _NOW)
    settings = _settings()
    factory = StubFactory(
        StubAdapter(
            approved_address=settings.hl_testnet_agent_address,
            error=ExchangeDown("hyperliquid is unavailable"),
        )
    )
    lines: list[str] = []
    code = await module.run_check(
        ["check_connect_flow_testnet.py", "--run"],
        output=lines.append,
        settings=settings,
        factory=factory,
    )
    text = "\n".join(lines)
    assert code == 1
    assert "D not-approved: RETRY_LATER" in lines
    assert "B activate: RETRY_LATER" in lines
    assert lines[-1] == "all stages as expected: no"
    _assert_closed(factory)
    _assert_clean(text, settings)
