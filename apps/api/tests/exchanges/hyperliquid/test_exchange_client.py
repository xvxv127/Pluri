"""Testnet exchange client. Fake transport. No real network and no real key."""

from __future__ import annotations

import json
from collections.abc import Callable

import httpx
import pytest

from pluri_api.domain.errors import (
    ExchangeDown,
    ExchangeRejected,
    RateLimited,
    UnknownOutcome,
    ValidationFailed,
)
from pluri_api.exchanges.hyperliquid.exchange_client import (
    TESTNET_EXCHANGE_URL,
    HyperliquidExchangeClient,
)
from pluri_api.exchanges.hyperliquid.info_client import (
    HyperliquidInfoClient,
    HyperliquidNetwork,
    reset_shared_limiters,
    shared_limiter,
)

_ACTION = {"type": "cancel", "cancels": [{"a": 0, "o": 1}]}
_SIGNATURE = {"r": "0x" + "11" * 20, "s": "0x" + "22" * 20, "v": 27}
_KEY_MARKER = "private-key-marker-do-not-leak"
_SIG_MARKER = "signature-marker-do-not-leak"


@pytest.fixture(autouse=True)
def _fresh_limiters() -> None:
    reset_shared_limiters()
    yield
    reset_shared_limiters()


def _client(handler: Callable[[httpx.Request], httpx.Response]) -> HyperliquidExchangeClient:
    return HyperliquidExchangeClient(
        HyperliquidNetwork.TESTNET,
        transport=httpx.MockTransport(handler),
    )


@pytest.mark.asyncio
async def test_mainnet_is_refused() -> None:
    with pytest.raises(ValidationFailed, match="testnet only"):
        HyperliquidExchangeClient(HyperliquidNetwork.MAINNET)


@pytest.mark.asyncio
async def test_ok_response_sends_one_request_with_only_the_signed_fields() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"status": "ok", "response": {"type": "cancel"}})

    client = _client(handler)
    try:
        payload = await client.post_action(_ACTION, 7, _SIGNATURE)
    finally:
        await client.aclose()
    assert payload["status"] == "ok"
    assert len(seen) == 1
    assert str(seen[0].url) == TESTNET_EXCHANGE_URL
    body = json.loads(seen[0].content.decode("utf-8"))
    assert set(body) == {"action", "nonce", "signature"}
    assert set(body["signature"]) == {"r", "s", "v"}
    assert body["nonce"] == 7
    assert "expiresAfter" not in body


@pytest.mark.asyncio
async def test_expires_after_is_sent_as_expiresAfter_and_nothing_else_changes() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"status": "ok", "response": {"type": "cancel"}})

    client = _client(handler)
    try:
        await client.post_action(_ACTION, 7, _SIGNATURE, expires_after=1_700_000_008_000)
    finally:
        await client.aclose()
    body = json.loads(seen[0].content.decode("utf-8"))
    assert set(body) == {"action", "nonce", "signature", "expiresAfter"}
    assert body["action"] == _ACTION
    assert body["nonce"] == 7
    assert body["signature"] == _SIGNATURE
    assert body["expiresAfter"] == 1_700_000_008_000


@pytest.mark.asyncio
@pytest.mark.parametrize("expires_after", [True, False, -1, 1.5, "8"])
async def test_invalid_expires_after_is_rejected(expires_after: object) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("invalid expires_after must not be sent")

    client = _client(handler)
    try:
        with pytest.raises(ValidationFailed, match="exchange expires_after is invalid"):
            await client.post_action(_ACTION, 7, _SIGNATURE, expires_after=expires_after)
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_exchange_client_uses_the_same_limiter_as_the_info_client() -> None:
    limiter = shared_limiter(HyperliquidNetwork.TESTNET, clock=lambda: 0.0)
    before = await limiter.available()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "ok"})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    info = HyperliquidInfoClient(HyperliquidNetwork.TESTNET, http)
    client = HyperliquidExchangeClient(
        HyperliquidNetwork.TESTNET,
        transport=httpx.MockTransport(handler),
    )
    try:
        await client.post_action(_ACTION, 1, _SIGNATURE)
        after = await limiter.available()
    finally:
        await client.aclose()
        await http.aclose()
    assert info._limiter is limiter
    assert client._limiter is limiter
    assert after == before - 1


@pytest.mark.asyncio
async def test_429_penalizes_the_limiter_and_is_rate_limited() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(429, json={"error": "slow down"})

    client = _client(handler)
    limiter = client._limiter
    try:
        with pytest.raises(RateLimited, match="rate limit was hit"):
            await client.post_action(_ACTION, 1, _SIGNATURE)
        available = await limiter.available()
    finally:
        await client.aclose()
    assert calls["n"] == 1
    assert available < 0


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [httpx.ConnectError("no"), httpx.ConnectTimeout("no")])
async def test_connect_failure_is_exchange_down(error: Exception) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise error

    client = _client(handler)
    try:
        with pytest.raises(ExchangeDown, match="unavailable"):
            await client.post_action(_ACTION, 1, _SIGNATURE)
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [httpx.ReadTimeout("no"), httpx.ReadError("no"), httpx.RemoteProtocolError("no")],
)
async def test_unclear_transport_failure_is_unknown(error: Exception) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise error

    client = _client(handler)
    try:
        with pytest.raises(UnknownOutcome, match="unknown"):
            await client.post_action(_ACTION, 1, _SIGNATURE)
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_5xx_invalid_json_and_non_object_are_unknown() -> None:
    replies = [
        httpx.Response(503, text="no"),
        httpx.Response(200, text="not-json"),
        httpx.Response(200, json=["no"]),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return replies.pop(0)

    client = _client(handler)
    try:
        for _ in range(3):
            with pytest.raises(UnknownOutcome):
                await client.post_action(_ACTION, 1, _SIGNATURE)
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_other_4xx_is_rejected_with_the_status_only() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, text="body must not appear")

    client = _client(handler)
    try:
        with pytest.raises(ExchangeRejected) as caught:
            await client.post_action(_ACTION, 1, _SIGNATURE)
    finally:
        await client.aclose()
    text = str(caught.value) + caught.value.exchange_text
    assert "422" in text
    assert "body must not appear" not in text


@pytest.mark.asyncio
async def test_top_level_err_is_rejected_with_a_safe_reason() -> None:
    address = "0x" + "ab" * 20

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "err", "response": "failed " + address})

    client = _client(handler)
    try:
        with pytest.raises(ExchangeRejected) as caught:
            await client.post_action(_ACTION, 1, _SIGNATURE)
    finally:
        await client.aclose()
    assert address not in str(caught.value)
    assert "0x..." in str(caught.value)


@pytest.mark.asyncio
async def test_key_and_signature_never_appear_in_errors() -> None:
    signature = {"r": _SIG_MARKER, "s": _SIG_MARKER, "v": 27}
    action = {"type": "cancel", "cancels": [{"a": 0, "o": 1}], "note": _KEY_MARKER}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text=_KEY_MARKER + _SIG_MARKER)

    client = _client(handler)
    try:
        with pytest.raises(UnknownOutcome) as caught:
            await client.post_action(action, 1, signature)
    finally:
        await client.aclose()
    text = str(caught.value) + repr(caught.value)
    assert _KEY_MARKER not in text
    assert _SIG_MARKER not in text
