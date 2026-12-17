"""Account capture sanitizer. No network and no real address."""

import importlib.util
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from pluri_api.settings import HyperliquidTestnetMasterAddress

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "capture_hyperliquid_account.py"
_MASTER = "0x" + ("ab" * 20)
_AGENT = "0x" + ("cd" * 20)
_OTHER = "0x" + ("ef" * 20)
_OTHER_AGAIN = "0x" + ("12" * 20)
_HASH = "0x" + ("34" * 32)
_HASH_AGAIN = "0x" + ("56" * 32)
_CLOID = "0x" + ("78" * 16)


def _script():
    spec = importlib.util.spec_from_file_location("capture_hyperliquid_account", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _payload() -> dict[str, object]:
    return {
        "user": _MASTER.upper(),
        "nested": [
            {
                "agent": _AGENT,
                "hash": _HASH,
                "coin": "BTC",
                "oid": 15,
                "cloid": _CLOID,
                "px": "1.5",
            },
            _MASTER.lower(),
            _OTHER,
        ],
        "again": _OTHER.upper(),
        "other": _OTHER_AGAIN,
        "same_hash": _HASH.lower(),
        "hash2": _HASH_AGAIN,
    }


def test_sanitizer_replaces_addresses_and_hashes_and_keeps_the_rest() -> None:
    module = _script()
    sanitized = module.sanitize_account_payload(_payload(), _MASTER, {_AGENT})
    assert sanitized["user"] == "0x" + ("1" * 40)
    assert sanitized["nested"][0]["agent"] == "0x" + ("2" * 40)
    assert sanitized["nested"][1] == "0x" + ("1" * 40)
    assert sanitized["nested"][0]["coin"] == "BTC"
    assert sanitized["nested"][0]["oid"] == 15
    assert sanitized["nested"][0]["cloid"] == _CLOID
    assert sanitized["nested"][0]["px"] == "1.5"
    assert module.forbidden_tokens(str(sanitized), _MASTER) == []
    rendered = json.dumps(sanitized)
    assert module.final_guard_finds_secret(rendered, _MASTER) is False


def test_sanitizer_mappings_are_consistent() -> None:
    module = _script()
    sanitized = module.sanitize_account_payload(_payload(), _MASTER, {_AGENT})
    first_other = "0x" + ("3" * 36) + "0001"
    second_other = "0x" + ("3" * 36) + "0002"
    first_hash = "0x" + ("0" * 60) + "0001"
    second_hash = "0x" + ("0" * 60) + "0002"
    assert sanitized["nested"][2] == first_other
    assert sanitized["again"] == first_other
    assert sanitized["other"] == second_other
    assert sanitized["nested"][0]["hash"] == first_hash
    assert sanitized["same_hash"] == first_hash
    assert sanitized["hash2"] == second_hash


def test_refuses_to_write_when_the_master_address_remains(tmp_path: Path) -> None:
    module = _script()
    target = tmp_path / "leaked.json"
    leaked = '{"user": "' + _MASTER + '"}'
    with pytest.raises(module.SanitizedOutputRefused) as caught:
        module.write_sanitized_text(target, leaked, _MASTER)
    assert not target.exists()
    assert _MASTER.lower() not in str(caught.value).lower()
    assert str(caught.value) == "refusing to write sanitized output"


def test_final_guard_flags_long_hex_and_the_master_but_not_fakes() -> None:
    module = _script()
    guard = module.final_guard_finds_secret
    assert guard("0x" + ("ab" * 25), _MASTER) is True
    assert guard("ab" * 32, _MASTER) is True
    assert guard("cd" * 35, _MASTER) is True
    assert guard("account " + _MASTER.lower() + " is here", _MASTER) is True
    assert guard("0x" + ("1" * 40), _MASTER) is False
    assert guard(("0x" + ("2" * 40)).upper(), _MASTER) is False
    assert guard("0x" + ("3" * 36) + "0001", _MASTER) is False
    assert guard("0x" + ("0" * 60) + "00ab", _MASTER) is False


def test_order_status_queries_use_frontend_orders_and_fills() -> None:
    module = _script()
    cloid = "0x" + ("ab" * 16)
    frontend = [
        {"coin": "BTC", "oid": 10, "cloid": cloid},
        {"coin": "ETH", "oid": 11, "cloid": None},
    ]
    fills = [
        {"coin": "BTC", "oid": 20},
        {"coin": "BTC", "oid": 20},
        {"coin": "ETH", "oid": 21},
        {"oid": None},
        {"coin": "SOL", "oid": 22},
        {"coin": "DOGE", "oid": 23},
    ]
    assert module.order_status_queries(frontend, fills) == [
        ("orderStatus_open_oid", 10),
        ("orderStatus_open_cloid", cloid),
        ("orderStatus_filled_1", 20),
        ("orderStatus_filled_2", 21),
        ("orderStatus_filled_3", 22),
        ("orderStatus_unknown_oid", 1),
    ]
    no_cloid = module.order_status_queries([{"oid": 5, "cloid": None}], [])
    assert ("orderStatus_open_oid", 5) in no_cloid
    assert all(name != "orderStatus_open_cloid" for name, _oid in no_cloid)
    assert no_cloid[-1] == ("orderStatus_unknown_oid", 1)
    assert module.order_status_body(_MASTER, cloid) == {
        "type": "orderStatus",
        "user": _MASTER,
        "oid": cloid,
    }


def test_script_allows_only_the_testnet_info_url() -> None:
    module = _script()
    assert module.ALLOWED_URLS == frozenset({"https://api.hyperliquid-testnet.xyz/info"})
    with pytest.raises(SystemExit, match="not allowlisted"):
        module._require_allowed("https://api.hyperliquid.xyz/info")


def test_start_time_is_thirty_days_before_the_clock() -> None:
    module = _script()
    now = datetime(2026, 12, 17, 13, 0, tzinfo=UTC)
    expected = int((now - timedelta(days=30)).timestamp() * 1000)
    assert module.start_time_ms(now) == expected
    requests = dict(module.account_requests(_MASTER, expected))
    assert requests["userFillsByTime"]["startTime"] == expected
    assert requests["userFunding"]["startTime"] == expected
    assert "startTime" not in requests["historicalOrders"]
    assert requests["userAbstraction"] == {"type": "userAbstraction", "user": _MASTER}


def test_master_settings_do_not_keep_a_private_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = "do-not-keep-this-private-key"
    env_file = tmp_path / ".env.local"
    env_file.write_text(
        f"HL_TESTNET_AGENT_PRIVATE_KEY={marker}\nHL_TESTNET_MASTER_ADDRESS={_MASTER}\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("HL_TESTNET_MASTER_ADDRESS", raising=False)
    monkeypatch.setenv("HL_TESTNET_AGENT_PRIVATE_KEY", marker)
    monkeypatch.setattr("pluri_api.settings._ENV_LOCAL", env_file)
    settings = HyperliquidTestnetMasterAddress()
    assert set(HyperliquidTestnetMasterAddress.model_fields) == {"hl_testnet_master_address"}
    assert settings.hl_testnet_master_address == _MASTER
    rendered = f"{settings!r} {settings} {settings.model_dump()}"
    assert marker not in rendered


def test_invalid_master_address_is_not_echoed(monkeypatch: pytest.MonkeyPatch) -> None:
    leaked = "not-a-real-master-address"
    monkeypatch.setenv("HL_TESTNET_MASTER_ADDRESS", leaked)
    with pytest.raises(ValidationError) as caught:
        HyperliquidTestnetMasterAddress()
    assert leaked not in f"{caught.value} {caught.value!r}"


def test_valid_json_of_any_type_is_stored_unchanged() -> None:
    module = _script()
    string_payload, string_wrapped = module.interpret_response(200, b'"default"')
    assert string_payload == "default"
    assert string_wrapped is False
    list_payload, list_wrapped = module.interpret_response(200, b"[1, 2]")
    assert list_payload == [1, 2]
    assert list_wrapped is False
    object_payload, object_wrapped = module.interpret_response(200, b'{"coin": "BTC"}')
    assert object_payload == {"coin": "BTC"}
    assert object_wrapped is False
    null_payload, null_wrapped = module.interpret_response(200, b"null")
    assert null_payload is None
    assert null_wrapped is False


def test_plain_text_and_errors_are_wrapped() -> None:
    module = _script()
    text_payload, text_wrapped = module.interpret_response(200, b"not json")
    assert text_wrapped is True
    assert text_payload == {"http_status": 200, "body": "not json", "not_json": True}
    error_payload, error_wrapped = module.interpret_response(500, b'{"error": "no"}')
    assert error_wrapped is True
    assert error_payload == {"http_status": 500, "body": {"error": "no"}}
    assert "not_json" not in error_payload


def test_raw_file_keeps_exact_200_bytes_and_writes_wrappers(tmp_path: Path) -> None:
    module = _script()
    raw = b'"default"\n'
    payload, wrapped = module.interpret_response(200, raw)
    exact = tmp_path / "exact.json"
    module._write_raw(exact, raw, payload, wrapped)
    assert exact.read_bytes() == raw
    text_payload, text_wrapped = module.interpret_response(200, b"not json")
    wrapped_path = tmp_path / "wrapped.json"
    module._write_raw(wrapped_path, b"not json", text_payload, text_wrapped)
    assert json.loads(wrapped_path.read_text(encoding="utf-8"))["not_json"] is True


def test_item_count_follows_the_stored_shape() -> None:
    module = _script()
    assert module.item_count([1, 2, 3]) == 3
    assert module.item_count({"http_status": 500, "body": [1, 2]}) == 0
    assert module.item_count({"coin": "BTC"}) == 1
    assert module.item_count("default") == 1
    assert module.item_count(None) == 0


def test_manifest_entry_records_whether_the_response_was_wrapped() -> None:
    module = _script()
    entry = module.manifest_entry(
        "userAbstraction",
        {"type": "userAbstraction", "user": "0x" + ("1" * 40)},
        200,
        "2026-12-17T00:00:00+00:00",
        "default",
        False,
    )
    assert entry["wrapped"] is False
    assert entry["item_count"] == 1
    assert entry["file"] == "userAbstraction.json"


def test_guard_runs_before_sanitized_files_are_written(tmp_path: Path) -> None:
    module = _script()
    leaked = json.dumps(_MASTER)
    with pytest.raises(module.SanitizedOutputRefused) as caught:
        module.write_sanitized_capture(tmp_path, [("userAbstraction", leaked)], "{}\n", _MASTER)
    assert list(tmp_path.iterdir()) == []
    assert _MASTER.lower() not in str(caught.value).lower()
    safe = tmp_path / "safe"
    module.write_sanitized_capture(safe, [("userAbstraction", '"default"\n')], "{}\n", _MASTER)
    assert (safe / "userAbstraction.json").is_file()
    assert (safe / "manifest.json").is_file()


def test_capture_script_does_not_name_the_private_key() -> None:
    text = _SCRIPT.read_text(encoding="utf-8")
    assert "HL_TESTNET_AGENT_PRIVATE_KEY" not in text
    assert "HyperliquidTestnetSecrets" not in text
