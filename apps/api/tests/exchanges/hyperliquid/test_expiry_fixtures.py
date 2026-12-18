"""Recorded expiry and duplicate replies. No network, and the fixture files are not edited."""

from __future__ import annotations

import json
import re
from pathlib import Path

import httpx
import pytest

from pluri_api.domain.errors import ExchangeRejected
from pluri_api.exchanges.hyperliquid.account import VenueOrderState, parse_order_status
from pluri_api.exchanges.hyperliquid.exchange_client import HyperliquidExchangeClient
from pluri_api.exchanges.hyperliquid.exchange_responses import Resting, parse_order_response
from pluri_api.exchanges.hyperliquid.info_client import (
    HyperliquidNetwork,
    reset_shared_limiters,
)

_REPLIES = (
    Path(__file__).resolve().parents[2] / "fixtures" / "hyperliquid" / "expiry_replies"
)
_ACTION = {"type": "order", "orders": [{"a": 3, "b": True, "p": "1", "s": "1", "r": False}]}
_SIGNATURE = {"r": "0x" + "11" * 20, "s": "0x" + "22" * 20, "v": 27}
_PLACEHOLDER = "0x1111111111111111111111111111111111111111"
_OX64 = re.compile(r"(?i)0x[0-9a-fA-F]{64}")
_OX40 = re.compile(r"(?i)0x[0-9a-fA-F]{40}")
_PAYLOADS = (
    "A_stale.json",
    "A_orderStatus.json",
    "B_fresh.json",
    "B_orderStatus.json",
    "C_duplicate.json",
)


@pytest.fixture(autouse=True)
def _fresh_limiters() -> None:
    reset_shared_limiters()
    yield
    reset_shared_limiters()


def _load(name: str) -> object:
    return json.loads((_REPLIES / name).read_text(encoding="utf-8"))


def _has_key(value: object, name: str) -> bool:
    if isinstance(value, dict):
        if name in value:
            return True
        return any(_has_key(item, name) for item in value.values())
    if isinstance(value, list):
        return any(_has_key(item, name) for item in value)
    return False


@pytest.mark.asyncio
async def test_stale_fixture_is_a_top_level_expired_rejection() -> None:
    body = (_REPLIES / "A_stale.json").read_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body)

    client = HyperliquidExchangeClient(
        HyperliquidNetwork.TESTNET,
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(ExchangeRejected) as caught:
            await client.post_action(_ACTION, 7, _SIGNATURE)
    finally:
        await client.aclose()
    assert caught.value.exchange_text == "err"
    assert "Action already expired" in caught.value.message


def test_duplicate_client_id_rests_as_a_second_order() -> None:
    fresh = parse_order_response(_load("B_fresh.json"), 1)[0]
    duplicate = parse_order_response(_load("C_duplicate.json"), 1)[0]
    assert isinstance(fresh, Resting)
    assert isinstance(duplicate, Resting)
    assert fresh.cloid is not None
    assert duplicate.cloid == fresh.cloid
    assert duplicate.oid != fresh.oid


def test_stale_lookup_is_unknown_and_fresh_lookup_is_open() -> None:
    stale = parse_order_status(_load("A_orderStatus.json"))
    fresh_reply = parse_order_response(_load("B_fresh.json"), 1)[0]
    fresh_status = parse_order_status(_load("B_orderStatus.json"))
    assert stale.state is VenueOrderState.UNKNOWN_OID
    assert isinstance(fresh_reply, Resting)
    assert fresh_status.state is VenueOrderState.OPEN
    assert fresh_status.order is not None
    assert fresh_status.order.cloid == fresh_reply.cloid


def test_manifest_files_exist_and_request_bodies_omit_expires_after() -> None:
    manifest = json.loads((_REPLIES / "manifest.json").read_text(encoding="utf-8"))
    captures = manifest["captures"]
    names = [entry["file"] for entry in captures]
    assert names == list(_PAYLOADS)
    for entry in captures:
        path = _REPLIES / entry["file"]
        assert path.is_file()
        assert _has_key(entry.get("request_body"), "expiresAfter") is False


def test_expiry_fixtures_have_no_secret_or_real_address() -> None:
    for path in sorted(_REPLIES.glob("*.json")):
        text = path.read_text(encoding="utf-8")
        assert _OX64.search(text) is None
        for match in _OX40.findall(text):
            assert match.lower() == _PLACEHOLDER
