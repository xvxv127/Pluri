"""Agent-permission probe script. No network, no .env.local, and no real key."""

from __future__ import annotations

import importlib.util
import json
import logging
import re
import socket
import sys
from pathlib import Path

import httpx
import pytest
from eth_account import Account
from hypothesis import given
from hypothesis import strategies as st

from pluri_api.settings import HyperliquidTestnetSecrets

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "agent_permission_probe.py"
_KEY = "0x" + ("cd" * 32)
_MASTER = "0x" + ("11" * 20)
_OTHER = "0x" + ("22" * 20)
_THROWAWAY = "0x" + ("aa" * 20)
_THROWAWAY_AGENT = "0x" + ("bb" * 20)
_TOKEN_ID = "0x" + ("33" * 16)
_VAULT = "0x" + ("44" * 20)
_CLOCK = 1_700_000_000_123
_OX = re.compile(r"(?i)0x[0-9a-f]+")
_LONG = re.compile(r"\d{6,}")
_OX64 = re.compile(r"(?i)(?<![0-9a-fA-F])0x[0-9a-fA-F]{64}(?![0-9a-fA-F])")
_INFO = "https://api.hyperliquid-testnet.xyz/info"
_EXCHANGE = "https://api.hyperliquid-testnet.xyz/exchange"
_PHRASE = "YES PROBE AGENT PERMISSIONS ON TESTNET"
_RAW_UNAUTHORIZED = "User or API Wallet 0xabc does not exist"
_AGENT = Account.from_key(_KEY).address


def _script():
    spec = importlib.util.spec_from_file_location("agent_permission_probe", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _settings(**overrides: str) -> HyperliquidTestnetSecrets:
    values = {
        "hl_testnet_master_address": _MASTER,
        "hl_testnet_agent_address": _AGENT,
        "hl_testnet_agent_private_key": _KEY,
    }
    values.update(overrides)
    return HyperliquidTestnetSecrets(_env_file=None, **values)


def _spot_meta() -> dict[str, object]:
    return {"tokens": [{"name": "USDC", "tokenId": _TOKEN_ID}]}


class _FakeTransport(httpx.AsyncBaseTransport):
    def __init__(
        self,
        module: object,
        replies: list[object] | None = None,
        *,
        info_payload: object | None = None,
    ) -> None:
        self.module = module
        self.replies = list(replies or [])
        self.info_payload = _spot_meta() if info_payload is None else info_payload
        self.urls: list[str] = []
        self.exchange_bodies: list[object] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        allowed = getattr(self.module, "ALLOWED_URLS")
        if url not in allowed:
            raise AssertionError("url is not allowlisted")
        self.urls.append(url)
        if url == _INFO:
            return httpx.Response(200, json=self.info_payload, request=request)
        if url != _EXCHANGE:
            raise AssertionError("url is not allowlisted")
        self.exchange_bodies.append(json.loads(request.content.decode("utf-8")))
        if not self.replies:
            payload: object = {"status": "ok", "response": {"type": "default"}}
        else:
            payload = self.replies.pop(0)
        if payload == "timeout":
            raise httpx.ReadTimeout("timed out", request=request)
        if payload == "connect":
            raise httpx.ConnectError("connect failed", request=request)
        if payload == "non-json":
            return httpx.Response(200, content=b"not-json", request=request)
        return httpx.Response(200, json=payload, request=request)


def _throwaways() -> object:
    values = [_THROWAWAY, _THROWAWAY_AGENT]

    def factory() -> str:
        return values.pop(0)

    return factory


async def _run(
    module: object,
    argv: list[str],
    transport: _FakeTransport,
    *,
    confirm: str | None = None,
    settings: HyperliquidTestnetSecrets | None = None,
    lines: list[str] | None = None,
) -> int:
    captured = lines if lines is not None else []

    def output(line: object) -> None:
        captured.append(str(line))

    ask = None if confirm is None else (lambda: confirm)
    return await module.run_probe(
        argv,
        output=output,
        confirm=ask,
        settings=_settings() if settings is None else settings,
        transport=transport,
        clock=lambda: _CLOCK,
        throwaway_factory=_throwaways(),
    )


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def _blocked(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("network is forbidden")

    monkeypatch.setattr(socket, "create_connection", _blocked)


def test_allowlist_is_exactly_the_two_testnet_urls() -> None:
    module = _script()
    assert module.ALLOWED_URLS == frozenset({_INFO, _EXCHANGE})
    assert module.ALLOWED_ACCOUNT_REFS == frozenset({"agent-probe"})


def test_mainnet_url_is_refused() -> None:
    module = _script()
    with pytest.raises(SystemExit, match="not allowlisted"):
        module.require_allowed("https://api.hyperliquid.xyz/exchange")
    with pytest.raises(SystemExit, match="not allowlisted"):
        module.require_allowed("https://api.hyperliquid.xyz/info")


def test_unknown_account_ref_is_refused() -> None:
    module = _script()
    with pytest.raises(SystemExit, match="not allowlisted"):
        module.require_allowed_account("engine-live-check")


@pytest.mark.asyncio
async def test_dry_run_sends_nothing(no_network: None) -> None:
    module = _script()
    transport = _FakeTransport(module)
    lines: list[str] = []
    code = await _run(module, [], transport, lines=lines)
    assert code == 0
    assert transport.exchange_bodies == []
    assert all(url == _INFO for url in transport.urls)
    assert "noop: would send" in lines
    assert "vaultTransfer: SKIPPED_NO_VAULT" in lines
    assert "SIGNING VERIFIED AGAINST OFFICIAL VECTORS" in lines


@pytest.mark.asyncio
async def test_send_without_typed_phrase_sends_nothing(no_network: None) -> None:
    module = _script()
    transport = _FakeTransport(module)
    lines: list[str] = []
    code = await _run(module, ["--send"], transport, confirm="", lines=lines)
    assert code == 1
    assert transport.exchange_bodies == []
    assert "refused: confirmation missing" in lines


@pytest.mark.asyncio
async def test_wrong_phrase_sends_nothing(no_network: None) -> None:
    module = _script()
    transport = _FakeTransport(module)
    lines: list[str] = []
    code = await _run(module, ["--send"], transport, confirm="YES", lines=lines)
    assert code == 1
    assert transport.exchange_bodies == []
    assert "refused: confirmation missing" in lines


@pytest.mark.asyncio
async def test_control_failure_stops_further_probes(no_network: None) -> None:
    module = _script()
    transport = _FakeTransport(
        module,
        replies=[{"status": "err", "response": _RAW_UNAUTHORIZED}],
    )
    lines: list[str] = []
    code = await _run(module, ["--send"], transport, confirm=_PHRASE, lines=lines)
    assert code == 1
    assert len(transport.exchange_bodies) == 1
    assert lines[-1] == "CONTROL FAILED"
    assert "withdraw3:" not in "\n".join(lines)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "User or API Wallet 0xabc does not exist",
        "USER OR API WALLET 0xabc DOES NOT EXIST",
        "user or api wallet 0xabc does not exist",
        "L1 error: User or API Wallet 0xabc does not exist.",
    ],
)
async def test_unauthorized_text_is_classified(text: str, no_network: None) -> None:
    module = _script()
    replies = [{"status": "ok"}] + [{"status": "err", "response": text}] * 10
    transport = _FakeTransport(module, replies=replies)
    lines: list[str] = []
    code = await _run(module, ["--send"], transport, confirm=_PHRASE, lines=lines)
    assert code == 0
    assert "withdraw3: SIGNER_NOT_AUTHORIZED" in "\n".join(lines)
    assert text not in "\n".join(lines)


@pytest.mark.asyncio
async def test_other_refusal_and_unclear_and_accepted(no_network: None) -> None:
    module = _script()
    replies: list[object] = [
        {"status": "ok"},
        {"status": "err", "response": "Insufficient balance"},
        "timeout",
        "connect",
        "non-json",
        {"status": "ok"},
        {"status": "weird"},
        {"status": "err", "response": "nope"},
        {"status": "err", "response": "nope"},
        {"status": "err", "response": "nope"},
    ]
    transport = _FakeTransport(module, replies=replies)
    lines: list[str] = []
    code = await _run(module, ["--send"], transport, confirm=_PHRASE, lines=lines)
    assert code == 0
    joined = "\n".join(lines)
    assert "noop: ACCEPTED" in joined
    assert "withdraw3: OTHER_REFUSAL reason=Insufficient balance" in joined
    assert "usdSend: UNCLEAR" in joined
    assert "spotSend: UNCLEAR signing not vector-verified" in joined
    assert "sendAsset: UNCLEAR signing not vector-verified" in joined
    assert "agentSendAsset: ACCEPTED signing not vector-verified" in joined
    assert "reason=" not in "\n".join(
        line for line in lines if ": ACCEPTED" in line or ": UNCLEAR" in line
    )


@pytest.mark.asyncio
async def test_one_request_per_probe_and_no_retries(no_network: None) -> None:
    module = _script()
    transport = _FakeTransport(module, replies=[{"status": "ok"}] * 10)
    lines: list[str] = []
    code = await _run(module, ["--send"], transport, confirm=_PHRASE, lines=lines)
    assert code == 0
    assert len(transport.exchange_bodies) == 10
    assert transport.urls.count(_EXCHANGE) == 10
    assert transport.urls.count(_INFO) == 1


@pytest.mark.asyncio
async def test_mainnet_flag_and_unknown_account_are_refused(no_network: None) -> None:
    module = _script()
    transport = _FakeTransport(module)
    with pytest.raises(SystemExit, match="not allowlisted"):
        await _run(
            module,
            ["--url", "https://api.hyperliquid.xyz/exchange"],
            transport,
        )
    with pytest.raises(SystemExit, match="not allowlisted"):
        await _run(module, ["--account", "other"], transport)
    assert transport.urls == []


@pytest.mark.asyncio
async def test_mismatched_key_is_refused(no_network: None) -> None:
    module = _script()
    transport = _FakeTransport(module)
    lines: list[str] = []
    settings = _settings(hl_testnet_agent_address=_OTHER)
    code = await _run(module, [], transport, settings=settings, lines=lines)
    assert code == 1
    assert transport.urls == []
    assert "refusing a key that does not match the configured agent" in lines
    assert _OTHER not in "\n".join(lines)
    assert _KEY not in "\n".join(lines)


@pytest.mark.asyncio
async def test_output_scan_hides_secrets_and_raw_replies(
    no_network: None, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _script()
    raw = "User or API Wallet 0xabc does not exist"
    replies = [{"status": "ok"}] + [{"status": "err", "response": raw}] * 9
    transport = _FakeTransport(module, replies=replies)
    lines: list[str] = []
    with caplog.at_level(logging.DEBUG):
        code = await _run(
            module,
            ["--send", "--vault-address", _VAULT],
            transport,
            confirm=_PHRASE,
            lines=lines,
        )
    captured = capsys.readouterr()
    blob = "\n".join(lines) + captured.out + captured.err + caplog.text
    assert code == 0
    forbidden = [
        _KEY,
        _KEY[2:],
        _MASTER,
        _AGENT,
        _THROWAWAY,
        _THROWAWAY_AGENT,
        _VAULT,
        _TOKEN_ID,
        "0.01",
        str(_CLOCK),
        raw,
        "signature",
    ]
    for item in forbidden:
        assert item.lower() not in blob.lower()
    assert _OX.search(blob) is None
    assert _LONG.search(blob) is None
    for body in transport.exchange_bodies:
        assert isinstance(body, dict)
        signature = body.get("signature")
        assert isinstance(signature, dict)
        for part in signature.values():
            assert str(part) not in blob


def test_new_sources_have_no_0x_64_hex_literal() -> None:
    paths = [
        _SCRIPT,
        Path(__file__).resolve(),
        Path(__file__).resolve().parents[1]
        / "src"
        / "pluri_api"
        / "exchanges"
        / "hyperliquid"
        / "probe_signing.py",
        Path(__file__).resolve().parents[1]
        / "tests"
        / "exchanges"
        / "hyperliquid"
        / "test_probe_signing.py",
    ]
    for path in paths:
        assert _OX64.search(path.read_text(encoding="utf-8")) is None


def test_classify_helpers_cover_result_classes() -> None:
    module = _script()
    assert module.classify_reply({"status": "ok"}) == "ACCEPTED"
    assert (
        module.classify_reply({"status": "err", "response": _RAW_UNAUTHORIZED})
        == "SIGNER_NOT_AUTHORIZED"
    )
    assert module.classify_reply({"status": "err", "response": "Insufficient"}) == "OTHER_REFUSAL"
    assert module.classify_reply(["not", "an", "object"]) == "UNCLEAR"


_ADDRESS_42 = "0x" + ("11" * 20)
_HEX64 = "ab" * 32
_ALLOWED_REASON = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz <>_:.',-()")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            f"User or API Wallet {_ADDRESS_42} does not exist",
            "User or API Wallet <HEX> does not exist",
        ),
        (
            "Must deposit before performing actions",
            "Must deposit before performing actions",
        ),
        (f"bad destination {_ADDRESS_42}", "bad destination <HEX>"),
        (_HEX64, "<TOKEN>"),
        ("0x" + ("cd" * 32), "<HEX>"),
        ("need 12.50 more", "need <N> more"),
        ("id abcdefghijklmnopqrstu1", "id <TOKEN>"),
        ("alpha\nbeta", "alpha beta"),
        ("caf\u00e9 down", "caf down"),
        ("x" * 150, "x" * 100),
        (
            "L1 error: User or API Wallet 0xabc does not exist.",
            "L<N> error: User or API Wallet <N>xabc does not exist.",
        ),
    ],
)
def test_redact_reason_table(raw: str, expected: str) -> None:
    module = _script()
    assert module.redact_reason(raw) == expected
    assert raw not in expected or raw == expected


def test_nested_error_object_is_read_one_level_deeper() -> None:
    module = _script()
    payload = {
        "status": "err",
        "response": {"error": {"message": "Must deposit before performing actions"}},
    }
    assert module.classify_reply(payload) == "OTHER_REFUSAL"
    assert module.reason_for_payload(payload) == "Must deposit before performing actions"
    nested_signer = {
        "status": "err",
        "response": {
            "data": {"error": f"User or API Wallet {_ADDRESS_42} does not exist"}
        },
    }
    assert module.classify_reply(nested_signer) == "SIGNER_NOT_AUTHORIZED"
    assert module.reason_for_payload(nested_signer) == (
        "User or API Wallet <HEX> does not exist"
    )
    assert module.reason_for_payload({"status": "err"}) == "NO_TEXT"


@given(
    address=st.from_regex(r"0x[0-9a-fA-F]{40}", fullmatch=True),
    prefix=st.text(max_size=40),
    suffix=st.text(max_size=40),
)
def test_redact_reason_hides_generated_addresses(
    address: str, prefix: str, suffix: str
) -> None:
    module = _script()
    redacted = module.redact_reason(f"{prefix}{address}{suffix}")
    assert address.lower() not in redacted.lower()
    assert re.search(r"(?i)[0-9a-f]{8,}", redacted) is None
    assert re.search(r"\d", redacted) is None
    assert len(redacted) <= 100
    assert set(redacted) <= _ALLOWED_REASON


@pytest.mark.asyncio
async def test_full_script_prints_redacted_reasons_only(no_network: None) -> None:
    module = _script()
    raw = f"User or API Wallet {_ADDRESS_42} does not exist"
    replies = [{"status": "ok"}] + [{"status": "err", "response": raw}] * 9
    transport = _FakeTransport(module, replies=replies)
    lines: list[str] = []
    code = await _run(
        module,
        ["--send", "--vault-address", _VAULT],
        transport,
        confirm=_PHRASE,
        lines=lines,
    )
    blob = "\n".join(lines)
    assert code == 0
    assert "noop: ACCEPTED" in lines
    assert "reason=" not in "noop: ACCEPTED"
    assert any("reason=" in line for line in lines)
    expected = (
        "withdraw3: SIGNER_NOT_AUTHORIZED "
        "reason=User or API Wallet <HEX> does not exist"
    )
    assert expected in lines
    assert raw not in blob
    assert _ADDRESS_42.lower() not in blob.lower()
    assert "0.01" not in blob
    assert str(_CLOCK) not in blob
    for body in transport.exchange_bodies:
        assert isinstance(body, dict)
        signature = body.get("signature")
        assert isinstance(signature, dict)
        for part in signature.values():
            assert str(part) not in blob
        nonce = body.get("nonce")
        assert str(nonce) not in blob
    for line in lines:
        if ": ACCEPTED" in line:
            assert "reason=" not in line
