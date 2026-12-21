"""Hyperliquid info client. The transport is fake. No real network and no real address."""

import asyncio
import logging
from collections.abc import Callable

import httpx
import pytest

from pluri_api.domain.errors import ExchangeDown, ExchangeRejected, RateLimited, ValidationFailed
from pluri_api.exchanges.hyperliquid.info_client import (
    INFO_URLS,
    HyperliquidInfoClient,
    HyperliquidNetwork,
    WeightedLimiter,
    info_weight,
    reset_shared_limiters,
)

_SECRET = "pluri-info-secret-marker"
_ADDRESS = "0x" + ("cd" * 20)
_WEIGHT_TWO = (
    "clearinghouseState",
    "spotClearinghouseState",
    "l2Book",
    "allMids",
    "orderStatus",
)
_WEIGHT_TWENTY = (
    "meta",
    "metaAndAssetCtxs",
    "spotMeta",
    "frontendOpenOrders",
    "userFills",
    "userFillsByTime",
    "historicalOrders",
    "userFunding",
    "userFees",
    "userRateLimit",
    "extraAgents",
    "subAccounts",
    "userAbstraction",
    "delegatorSummary",
    "userVaultEquities",
)


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture(autouse=True)
def _fresh_limiters() -> None:
    reset_shared_limiters()
    yield
    reset_shared_limiters()


def _client(
    handler: Callable[[httpx.Request], httpx.Response],
    network: HyperliquidNetwork = HyperliquidNetwork.TESTNET,
    **kwargs: object,
) -> tuple[httpx.AsyncClient, HyperliquidInfoClient]:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    info = HyperliquidInfoClient(network, http, random_source=lambda: 0.0, **kwargs)
    return http, info


@pytest.mark.parametrize("network", list(HyperliquidNetwork))
async def test_every_request_uses_the_fixed_info_url(network: HyperliquidNetwork) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json={"ok": True})

    http, info = _client(handler, network, capacity=1000)
    async with http:
        assert await info.post_info("meta") == {"ok": True}
    assert seen == [INFO_URLS[network]]
    assert seen[0].endswith("/info")


async def test_json_passthrough_includes_a_string_and_null() -> None:
    payloads = [b'"unifiedAccount"', b"null", b"[1, 2]"]
    seen: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.content)
        return httpx.Response(200, content=payloads[len(seen) - 1])

    http, info = _client(handler)
    async with http:
        assert await info.post_info("userAbstraction", user=_ADDRESS) == "unifiedAccount"
        assert await info.post_info("subAccounts", user=_ADDRESS) is None
        assert await info.post_info("allMids") == [1, 2]
    assert b"unifiedAccount" not in seen[0] or b'"type"' in seen[0]
    assert _ADDRESS.encode() in seen[0]
    assert b"/exchange" not in seen[0]


async def test_non_json_success_is_a_malformed_response(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=f"not-json {_SECRET}".encode())

    http, info = _client(handler)
    async with http:
        with pytest.raises(ExchangeDown) as caught:
            await info.post_info("meta")
    assert str(caught.value) == "hyperliquid info response was not valid JSON"
    assert _SECRET not in str(caught.value)
    assert _SECRET not in caplog.text


async def test_rate_limit_response_is_not_retried_and_the_next_call_can_succeed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    clock = _Clock()
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, json={"body": _SECRET, "user": _ADDRESS})
        return httpx.Response(200, json={"ok": True})

    # Capacity 60 refills one token per second. allMids costs 2.
    # A 10 second penalty leaves the bucket at -10, so the next acquire waits 12.
    http, info = _client(handler, clock=clock, sleep=clock.sleep, capacity=60)
    async with http:
        with pytest.raises(RateLimited) as caught:
            await info.post_info("allMids", user=_ADDRESS)
        assert await info.post_info("allMids") == {"ok": True}
    assert calls["n"] == 2
    assert clock.sleeps == [12.0]
    assert str(caught.value) == "hyperliquid info rate limit was hit"
    assert _SECRET not in str(caught.value)
    assert _ADDRESS not in str(caught.value)
    assert _SECRET not in caplog.text
    assert _ADDRESS not in caplog.text


async def test_three_server_errors_then_give_up(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    clock = _Clock()
    calls = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(500, content=_SECRET.encode())

    http, info = _client(handler, clock=clock, sleep=clock.sleep)
    async with http:
        with pytest.raises(ExchangeDown) as caught:
            await info.post_info("meta")
    assert calls["n"] == 3
    assert clock.sleeps == [0.25, 0.5]
    assert str(caught.value) == "hyperliquid info is unavailable"
    assert _SECRET not in str(caught.value)
    assert _SECRET not in caplog.text


async def test_timeout_then_success() -> None:
    clock = _Clock()
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ReadTimeout("timed out")
        return httpx.Response(200, json={"ok": True})

    http, info = _client(handler, clock=clock, sleep=clock.sleep)
    async with http:
        assert await info.post_info("spotMeta") == {"ok": True}
    assert calls["n"] == 2
    assert clock.sleeps == [0.25]


async def test_redirect_is_not_followed() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(302, headers={"location": f"https://example.invalid/{_SECRET}"})

    http, info = _client(handler)
    async with http:
        with pytest.raises(ExchangeRejected) as caught:
            await info.post_info("l2Book", coin="ETH")
    assert seen == [INFO_URLS[HyperliquidNetwork.TESTNET]]
    assert str(caught.value) == "hyperliquid info redirect was not followed"
    assert caught.value.exchange_text == "302"
    assert _SECRET not in str(caught.value)


async def test_other_client_error_keeps_only_the_status_code(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"user": _ADDRESS, "detail": _SECRET})

    http, info = _client(handler)
    async with http:
        with pytest.raises(ExchangeRejected) as caught:
            await info.post_info("orderStatus", user=_ADDRESS, oid=1)
    assert str(caught.value) == "hyperliquid info request was rejected"
    assert caught.value.exchange_text == "400"
    assert _SECRET not in str(caught.value)
    assert _ADDRESS not in str(caught.value)
    assert _SECRET not in caplog.text
    assert _ADDRESS not in caplog.text


async def test_active_asset_data_sends_the_expected_body() -> None:
    seen: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.content)
        return httpx.Response(200, json={"ok": True})

    http, info = _client(handler)
    async with http:
        assert await info.post_info("activeAssetData", user=_ADDRESS, coin="BTC") == {"ok": True}
    assert len(seen) == 1
    assert seen[0] == (
        b'{"type":"activeAssetData","user":"' + _ADDRESS.encode() + b'","coin":"BTC"}'
    )


@pytest.mark.parametrize(
    "params",
    [
        {"user": "0x1234", "coin": "BTC"},
        {"user": _ADDRESS, "coin": ""},
        {"user": _ADDRESS, "coin": "BT C"},
        {"user": _ADDRESS},
        {"coin": "BTC"},
        {"user": _ADDRESS, "coin": "BTC", "extra": "no"},
    ],
)
async def test_active_asset_data_refuses_bad_params_before_sending(
    params: dict[str, str],
) -> None:
    sent: list[int] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        sent.append(1)
        return httpx.Response(200, json={})

    http, info = _client(handler)
    async with http:
        with pytest.raises(ValidationFailed):
            await info.post_info("activeAssetData", **params)
    assert sent == []


def test_active_asset_data_weight_is_20() -> None:
    assert info_weight("activeAssetData") == 20


async def test_unknown_request_type_is_still_refused_before_sending() -> None:
    sent: list[int] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        sent.append(1)
        return httpx.Response(200, json={})

    http, info = _client(handler)
    async with http:
        with pytest.raises(ValidationFailed) as caught:
            await info.post_info("notARealInfoType", user=_ADDRESS)
    assert sent == []
    assert str(caught.value) == "info request type is not allowed"


async def test_unknown_request_type_is_refused_before_sending() -> None:
    sent: list[int] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        sent.append(1)
        return httpx.Response(200, json={})

    http, info = _client(handler)
    async with http:
        with pytest.raises(ValidationFailed) as caught:
            await info.post_info("exchange", user=_ADDRESS)
    assert sent == []
    assert str(caught.value) == "info request type is not allowed"
    assert _ADDRESS not in str(caught.value)


def test_info_weight_table() -> None:
    for name in _WEIGHT_TWO:
        assert info_weight(name) == 2
    for name in _WEIGHT_TWENTY:
        assert info_weight(name) == 20
    assert info_weight("userFills", 0) == 20
    assert info_weight("userFills", 1) == 21
    assert info_weight("userFillsByTime", 20) == 21
    assert info_weight("historicalOrders", 21) == 22
    assert info_weight("userFunding", 40) == 22
    assert info_weight("meta", 100) == 20
    with pytest.raises(ValidationFailed):
        info_weight("exchange")


async def test_limiter_is_shared_and_refuses_a_long_wait() -> None:
    clock = _Clock()

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    http, first = _client(handler, clock=clock, sleep=clock.sleep, capacity=4, max_wait_seconds=10)
    _second_http, second = _client(handler, clock=clock, sleep=clock.sleep, capacity=1200)
    assert first._limiter is second._limiter
    assert first._limiter.capacity == 4
    async with http:
        await first.post_info("allMids")
        await second.post_info("orderStatus", user=_ADDRESS, oid=1)
        assert await first._limiter.available() == 0
        with pytest.raises(RateLimited) as caught:
            await first.post_info("clearinghouseState", user=_ADDRESS)
    assert str(caught.value) == "hyperliquid info rate limit wait is too long"
    assert _ADDRESS not in str(caught.value)
    assert clock.sleeps == []


async def test_post_response_extra_charge_can_pass_zero() -> None:
    clock = _Clock()

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[{"id": index} for index in range(40)])

    limiter = WeightedLimiter(capacity=60, max_wait_seconds=5, clock=clock, sleep=clock.sleep)
    http, info = _client(handler, limiter=limiter)
    async with http:
        await info.post_info("userFills", user=_ADDRESS)
    # Upfront 20 plus ceil(40 / 20) = 2. Bucket starts at 60.
    assert await limiter.available() == 38
    await limiter.charge(50)
    assert await limiter.available() == -12


async def test_capacity_cannot_exceed_the_official_budget() -> None:
    with pytest.raises(ValidationFailed):
        WeightedLimiter(capacity=1201)


def test_urls_are_only_the_two_fixed_info_endpoints() -> None:
    assert set(INFO_URLS) == {HyperliquidNetwork.TESTNET, HyperliquidNetwork.MAINNET}
    assert INFO_URLS[HyperliquidNetwork.TESTNET] == "https://api.hyperliquid-testnet.xyz/info"
    assert INFO_URLS[HyperliquidNetwork.MAINNET] == "https://api.hyperliquid.xyz/info"
    with pytest.raises(TypeError):
        INFO_URLS[HyperliquidNetwork.TESTNET] = "https://example.invalid/info"  # type: ignore[index]


async def test_two_retries_pay_three_times_the_base_weight() -> None:
    clock = _Clock()

    async def pause(seconds: float) -> None:
        clock.sleeps.append(seconds)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, content=_SECRET.encode())

    limiter = WeightedLimiter(capacity=120, max_wait_seconds=30, clock=clock, sleep=pause)
    http, info = _client(handler, limiter=limiter, sleep=pause)
    async with http:
        with pytest.raises(ExchangeDown) as caught:
            await info.post_info("meta")
    assert str(caught.value) == "hyperliquid info is unavailable"
    assert _SECRET not in str(caught.value)
    assert await limiter.available() == 120 - (3 * info_weight("meta"))


async def test_sleeping_acquire_does_not_block_the_bucket() -> None:
    entered = asyncio.Event()
    release = asyncio.Event()
    sleeps = {"n": 0}

    async def blocking_sleep(_seconds: float) -> None:
        sleeps["n"] += 1
        if sleeps["n"] == 1:
            entered.set()
            await release.wait()
        await asyncio.sleep(0)

    limiter = WeightedLimiter(
        capacity=60,
        max_wait_seconds=30,
        clock=lambda: 0.0,
        sleep=blocking_sleep,
    )
    task = asyncio.create_task(limiter.acquire(61))
    await asyncio.wait_for(entered.wait(), timeout=1)
    await asyncio.wait_for(limiter.charge(1), timeout=1)
    assert await asyncio.wait_for(limiter.available(), timeout=1) == 59
    release.set()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_long_cooldown_makes_the_next_acquire_give_up() -> None:
    clock = _Clock()
    calls = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(429, content=_SECRET.encode())

    limiter = WeightedLimiter(capacity=60, max_wait_seconds=5, clock=clock, sleep=clock.sleep)
    http, info = _client(handler, limiter=limiter, sleep=clock.sleep, cooldown_seconds=40)
    async with http:
        with pytest.raises(RateLimited):
            await info.post_info("allMids")
        with pytest.raises(RateLimited) as caught:
            await info.post_info("allMids")
    assert calls["n"] == 1
    assert clock.sleeps == []
    assert str(caught.value) == "hyperliquid info rate limit wait is too long"
    assert _SECRET not in str(caught.value)


async def test_invalid_utf8_body_uses_a_fixed_message() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"\xff\xfe" + _SECRET.encode())

    http, info = _client(handler)
    async with http:
        with pytest.raises(ExchangeDown) as caught:
            await info.post_info("meta")
    assert str(caught.value) == "hyperliquid info response was not valid JSON"
    assert caught.value.__cause__ is None
    assert _SECRET not in str(caught.value)


async def test_decoding_and_protocol_errors_are_not_retried() -> None:
    for error in (httpx.DecodingError(_SECRET), httpx.UnsupportedProtocol(_SECRET)):
        calls = {"n": 0}

        def handler(_request: httpx.Request, raised: Exception = error) -> httpx.Response:
            calls["n"] += 1
            raise raised

        http, info = _client(handler)
        async with http:
            with pytest.raises(ExchangeDown) as caught:
                await info.post_info("meta")
        assert calls["n"] == 1
        assert str(caught.value) == "hyperliquid info is unavailable"
        assert caught.value.__cause__ is None
        assert _SECRET not in str(caught.value)
