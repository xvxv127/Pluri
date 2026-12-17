"""Secret settings and the testnet agent check. No network and no real key."""

import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import pytest
from eth_account import Account
from pydantic import ValidationError

from pluri_api.settings import HyperliquidTestnetSecrets

_REPO_ROOT = Path(__file__).resolve().parents[3]
_EXAMPLE = Path(__file__).resolve().parents[1] / ".env.example"
_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "verify_hyperliquid_agent.py"
_ADDRESS = "0x" + ("ab" * 20)
_KEY = "0x" + ("cd" * 32)
# The only allowed 0x + 64-hex strings are fake hashes: 0x, then 60 zeros, then 4 hex
# digits. They are allowed only inside the testnet_account fixtures folder. Nothing else.
_ALLOWED_OX64: frozenset[str] = frozenset()
_ACCOUNT_FIXTURES = "apps/api/tests/fixtures/hyperliquid/testnet_account/"
_FAKE_HASH = re.compile(r"(?i)0x0{60}[0-9a-fA-F]{4}")
_OX64 = re.compile(r"(?i)(?<![0-9a-fA-F])0x[0-9a-fA-F]{64}(?![0-9a-fA-F])")
_HEX64 = re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{64}(?![0-9a-fA-F])")
_REAL_ADDRESS = re.compile(r"(?i)(?<![0-9a-fA-F])0x[0-9a-fA-F]{40}(?![0-9a-fA-F])")


def _script():
    spec = importlib.util.spec_from_file_location("verify_hyperliquid_agent", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _settings(**overrides: str) -> HyperliquidTestnetSecrets:
    values = {
        "hl_testnet_master_address": _ADDRESS,
        "hl_testnet_agent_address": _ADDRESS,
        "hl_testnet_agent_private_key": _KEY,
    }
    values.update(overrides)
    return HyperliquidTestnetSecrets(_env_file=None, **values)


def test_repr_and_str_hide_the_private_key() -> None:
    settings = _settings()
    rendered = repr(settings) + str(settings)
    assert _KEY not in rendered
    assert "cd" * 32 not in rendered


@pytest.mark.parametrize(
    "field",
    ["hl_testnet_master_address", "hl_testnet_agent_address"],
)
def test_invalid_address_error_does_not_echo_the_value(field: str) -> None:
    leaked = "not-a-real-address-do-not-echo"
    with pytest.raises(ValidationError) as caught:
        _settings(**{field: leaked})
    text = f"{caught.value} {caught.value!r}"
    assert leaked not in text
    assert "40 hex characters" in str(caught.value)


def test_invalid_private_key_error_does_not_echo_the_value() -> None:
    leaked = "not-a-real-private-key-do-not-echo"
    with pytest.raises(ValidationError) as caught:
        _settings(hl_testnet_agent_private_key=leaked)
    text = f"{caught.value} {caught.value!r}"
    assert leaked not in text
    assert "64 hex characters" in str(caught.value)


def test_env_example_has_no_key_or_real_address() -> None:
    text = _EXAMPLE.read_text(encoding="utf-8")
    assert _HEX64.search(text) is None
    assert _REAL_ADDRESS.search(text) is None
    assert "HL_TESTNET_MASTER_ADDRESS" in text
    assert "HL_TESTNET_AGENT_ADDRESS" in text
    assert "HL_TESTNET_AGENT_PRIVATE_KEY" in text


def test_derive_agent_address_matches_eth_account() -> None:
    # Generated here so a private key is not stored in the repository.
    account = Account.create()
    private_key = "0x" + account.key.hex().removeprefix("0x")
    derived = _script().derive_agent_address(private_key)
    assert derived.lower() == account.address.lower()


def test_mismatch_exits_with_status_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _script()
    monkeypatch.setattr(sys, "argv", ["verify_hyperliquid_agent.py"])

    class _Settings:
        hl_testnet_master_address = "0x" + ("11" * 20)
        hl_testnet_agent_address = "0x" + ("22" * 20)

    class _Response:
        status_code = 200
        text = "[]"

    class _Client:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def __enter__(self) -> object:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def post(self, url: str, json: object) -> _Response:
            assert url == "https://api.hyperliquid-testnet.xyz/info"
            return _Response()

    monkeypatch.setattr(module, "_load_settings", lambda: _Settings())
    monkeypatch.setattr(module, "_derived_address", lambda _settings: "0x" + ("33" * 20))
    monkeypatch.setattr(module.httpx, "Client", _Client)
    with pytest.raises(SystemExit) as caught:
        module.main()
    assert caught.value.code == 1
    output = capsys.readouterr().out
    assert "MISMATCH" in output
    assert "agent address does not appear in the response" in output
    assert "HTTP" not in output or "200" in output


def test_script_allows_only_the_testnet_info_url() -> None:
    module = _script()
    assert module.ALLOWED_URLS == frozenset({"https://api.hyperliquid-testnet.xyz/info"})
    with pytest.raises(SystemExit, match="not allowlisted"):
        module._require_allowed("https://api.hyperliquid.xyz/info")


def test_git_tracked_files_have_no_0x_private_keys() -> None:
    listed = subprocess.check_output(["git", "ls-files", "-z"], cwd=_REPO_ROOT)
    found: list[str] = []
    allowed = {item.lower() for item in _ALLOWED_OX64}
    for raw in listed.split(b"\0"):
        if not raw:
            continue
        relative = raw.decode()
        normalized = relative.replace("\\", "/")
        path = _REPO_ROOT / relative
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for match in _OX64.findall(text):
            in_account_fixtures = normalized.startswith(_ACCOUNT_FIXTURES)
            fake_hash_here = in_account_fixtures and _FAKE_HASH.fullmatch(match)
            if match.lower() not in allowed and not fake_hash_here:
                found.append(relative)
    assert found == []
