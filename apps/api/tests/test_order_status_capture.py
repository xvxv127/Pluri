"""Order-status capture selection and sanitizing. No network and no real address."""

import importlib.util
import json
from pathlib import Path

import pytest

_SCRIPT = (
    Path(__file__).resolve().parents[1] / "scripts" / "capture_hyperliquid_order_statuses.py"
)
_MASTER = "0x" + ("ab" * 20)
_HASH = "0x" + ("34" * 32)


def _script():
    spec = importlib.util.spec_from_file_location("capture_hyperliquid_order_statuses", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _row(status: str, oid: int) -> dict[str, object]:
    return {"order": {"oid": oid, "coin": "ETH"}, "status": status}


def test_selects_the_first_canceled_and_rejected_order_ids() -> None:
    module = _script()
    payload = [
        _row("filled", 1),
        _row("open", 2),
        {"order": {"oid": 3}},
        {"status": "canceled"},
        _row("canceled", 10),
        _row("scheduledCancel", 11),
        _row("userCanceled", 12),
        _row("minTradeNtlRejected", 20),
        _row("rejected", 21),
        "not-a-row",
    ]
    assert module.select_status_oids(payload) == {
        "orderStatus_canceled_oid": 10,
        "orderStatus_rejected_oid": 20,
    }
    assert module.select_status_oids({"status": "canceled"}) == {}
    assert module.select_status_oids([_row("filled", 1)]) == {}
    assert module.is_canceled_status("marginCanceled") is True
    assert module.is_canceled_status("filled") is False
    assert module.is_rejected_status("minTradeNtlRejected") is True
    assert module.is_rejected_status("canceled") is False


def test_sanitizer_replaces_addresses_and_hashes_and_keeps_the_order_id() -> None:
    module = _script()
    payload = {
        "status": "order",
        "order": {"order": {"coin": "ETH", "oid": 10, "hash": _HASH}, "status": "canceled"},
    }
    body = {"type": "orderStatus", "user": _MASTER, "oid": 10}
    text, sanitized_body = module.render_status_capture(payload, body, _MASTER)
    stored = json.loads(text)
    assert stored["order"]["order"]["oid"] == 10
    assert stored["order"]["order"]["coin"] == "ETH"
    assert stored["order"]["order"]["hash"] == "0x" + ("0" * 60) + "0001"
    assert sanitized_body["user"] == "0x" + ("1" * 40)
    assert sanitized_body["oid"] == 10
    assert module.account_capture.final_guard_finds_secret(text, _MASTER) is False
    assert _MASTER.lower() not in text.lower()


def test_append_does_not_change_existing_manifest_entries_or_files(tmp_path: Path) -> None:
    module = _script()
    existing = {"request_type": "userAbstraction", "file": "userAbstraction.json", "wrapped": False}
    (tmp_path / "manifest.json").write_text(
        json.dumps({"captures": [existing]}, indent=2) + "\n",
        encoding="utf-8",
    )
    kept = tmp_path / "userAbstraction.json"
    kept.write_text('"unifiedAccount"\n', encoding="utf-8")
    before = kept.read_bytes()
    module.write_status_captures(
        tmp_path,
        [("orderStatus_canceled_oid", "{}\n")],
        [{"request_type": "orderStatus_canceled_oid", "file": "orderStatus_canceled_oid.json"}],
        _MASTER,
    )
    assert kept.read_bytes() == before
    manifest = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["captures"][0] == existing
    assert manifest["captures"][1]["file"] == "orderStatus_canceled_oid.json"
    assert (tmp_path / "orderStatus_canceled_oid.json").read_text(encoding="utf-8") == "{}\n"


def test_refuses_to_write_when_the_master_address_remains(tmp_path: Path) -> None:
    module = _script()
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"captures": [{"file": "keep.json"}]}) + "\n", encoding="utf-8")
    before = manifest.read_bytes()
    leaked = '{"user": "' + _MASTER + '"}\n'
    with pytest.raises(module.account_capture.SanitizedOutputRefused):
        module.write_status_captures(
            tmp_path,
            [("orderStatus_rejected_oid", leaked)],
            [{"file": "orderStatus_rejected_oid.json"}],
            _MASTER,
        )
    assert manifest.read_bytes() == before
    assert not (tmp_path / "orderStatus_rejected_oid.json").exists()


def test_capture_script_does_not_name_the_private_key() -> None:
    text = _SCRIPT.read_text(encoding="utf-8")
    assert "HL_TESTNET_AGENT_PRIVATE_KEY" not in text
    assert "HyperliquidTestnetSecrets" not in text
    assert "api.hyperliquid.xyz" not in text
