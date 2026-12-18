"""Recorded exchange replies. No network, and the fixture files are not edited."""

from __future__ import annotations

import importlib.util
import json
from decimal import Decimal
from pathlib import Path

from pluri_api.exchanges.hyperliquid.account import BookSide, VenueOrderState, parse_order_status

_REPLIES = Path(__file__).resolve().parent / "fixtures" / "hyperliquid" / "exchange_replies"
_SCRIPT = (
    Path(__file__).resolve().parents[1] / "scripts" / "capture_hyperliquid_exchange_replies.py"
)
_PAYLOADS = (
    "A_place.json",
    "A_orderStatus_cloid.json",
    "A_cancel_cloid.json",
    "A_cancel_cloid_again.json",
    "B_place.json",
    "C_place.json",
    "D_sig_r.json",
    "D_sig_s.json",
)
_SIGNATURE_KEYS = frozenset({"signature", "nonce"})


def _load(name: str) -> object:
    return json.loads((_REPLIES / name).read_text(encoding="utf-8"))


def _script():
    spec = importlib.util.spec_from_file_location(
        "capture_hyperliquid_exchange_replies", _SCRIPT
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _has_signature_field(value: object) -> bool:
    if isinstance(value, dict):
        if _SIGNATURE_KEYS.intersection(value):
            return True
        if {"r", "s", "v"} <= set(value):
            return True
        return any(_has_signature_field(item) for item in value.values())
    if isinstance(value, list):
        return any(_has_signature_field(item) for item in value)
    return False


def test_recorded_cloid_status_is_the_open_btc_buy() -> None:
    parsed = parse_order_status(_load("A_orderStatus_cloid.json"))
    assert parsed.state is VenueOrderState.OPEN
    assert parsed.raw_status == "open"
    assert parsed.order is not None
    assert parsed.order.coin == "BTC"
    assert parsed.order.side is BookSide.BUY
    assert parsed.order.order_type == "Limit"
    assert parsed.order.tif == "Alo"
    assert parsed.order.remaining_size == Decimal("0.00039")
    assert parsed.order.cloid is not None


def test_signature_accepted_helper_reads_the_recorded_cancels() -> None:
    module = _script()
    assert module._accepted_cancel(_load("D_sig_r.json")) is True
    assert module._accepted_cancel(_load("D_sig_s.json")) is True
    assert module._accepted_cancel(_load("A_cancel_cloid_again.json")) is True
    assert (
        module._accepted_cancel({"status": "err", "response": "User or wallet rejected"})
        is False
    )


def test_exchange_reply_manifest_lists_the_eight_payloads() -> None:
    manifest = json.loads((_REPLIES / "manifest.json").read_text(encoding="utf-8"))
    captures = manifest["captures"]
    names = [entry["file"] for entry in captures]
    on_disk = {path.name for path in _REPLIES.glob("*.json") if path.name != "manifest.json"}
    assert names == list(_PAYLOADS)
    assert set(names) == on_disk
    assert len(names) == 8
    for entry in captures:
        assert entry.get("wrapped") is False
        path = _REPLIES / entry["file"]
        json.loads(path.read_text(encoding="utf-8"))
        assert _has_signature_field(entry.get("request_body")) is False
