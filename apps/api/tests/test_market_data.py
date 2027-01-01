"""Hyperliquid market snapshot. Fake info transport. No network."""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal

import httpx
import pytest

from pluri_api.exchanges.hyperliquid.info_client import (
    HyperliquidInfoClient,
    HyperliquidNetwork,
    reset_shared_limiters,
)
from pluri_api.markets.service import MarketDataService, MarketDataUnavailable

_META = {
    "universe": [
        {"name": "BTC", "szDecimals": 5, "maxLeverage": 50},
        {"name": "OLD", "szDecimals": 2, "maxLeverage": 3, "isDelisted": True},
    ]
}
_CTXS = [{"oraclePx": "100.5"}, {"oraclePx": "1.25"}]
_MIDS = {"BTC": "100.25", "OLD": "1.20"}


class _Clock:
    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class _Transport:
    def __init__(self) -> None:
        self.urls: list[str] = []
        self.types: list[str] = []
        self.fail = False
        self.started = asyncio.Event()
        self.release: asyncio.Event | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.urls.append(str(request.url))
        payload = json.loads(request.content.decode("utf-8"))
        request_type = payload.get("type")
        self.types.append(str(request_type))
        if self.fail:
            raise httpx.ConnectError("info down")
        if request_type == "metaAndAssetCtxs":
            self.started.set()
            return httpx.Response(200, json=[_META, _CTXS])
        if request_type == "allMids":
            return httpx.Response(200, json=_MIDS)
        raise AssertionError("unexpected info request")


@pytest.fixture(autouse=True)
def _fresh_limiters() -> None:
    reset_shared_limiters()
    yield
    reset_shared_limiters()


def _service(
    transport: _Transport, clock: _Clock, network: HyperliquidNetwork = HyperliquidNetwork.TESTNET
) -> tuple[httpx.AsyncClient, MarketDataService]:
    http = httpx.AsyncClient(transport=httpx.MockTransport(transport.handler))
    info = HyperliquidInfoClient(network, http, random_source=lambda: 0.0)
    return http, MarketDataService(info, clock=clock)


@pytest.mark.asyncio
async def test_snapshot_reads_universe_mid_and_oracle() -> None:
    transport = _Transport()
    clock = _Clock()
    http, service = _service(transport, clock)
    try:
        snapshot = await service.snapshot()
    finally:
        await http.aclose()
    assert snapshot.fetched_at_ms == 1_000_000
    assert [row.symbol for row in snapshot.markets] == ["BTC", "OLD"]
    btc = snapshot.markets[0]
    assert btc.exchange_code == "hyperliquid"
    assert btc.environment == "TESTNET"
    assert btc.size_decimals == 5
    assert btc.max_leverage == 50
    assert btc.mid == Decimal("100.25")
    assert btc.oracle == Decimal("100.5")
    assert btc.tradable is True
    old = snapshot.markets[1]
    assert old.tradable is False
    assert all("/exchange" not in url for url in transport.urls)
    assert all(url.endswith("/info") for url in transport.urls)
    assert transport.types == ["metaAndAssetCtxs", "allMids"]


@pytest.mark.asyncio
async def test_second_call_within_five_seconds_does_not_fetch() -> None:
    transport = _Transport()
    clock = _Clock()
    http, service = _service(transport, clock)
    try:
        first = await service.snapshot()
        clock.now = 1_004.9
        second = await service.snapshot()
    finally:
        await http.aclose()
    assert first is second
    assert transport.types == ["metaAndAssetCtxs", "allMids"]


@pytest.mark.asyncio
async def test_call_after_five_seconds_fetches_again() -> None:
    transport = _Transport()
    clock = _Clock()
    http, service = _service(transport, clock)
    try:
        await service.snapshot()
        clock.now = 1_005.0
        await service.snapshot()
    finally:
        await http.aclose()
    assert transport.types == ["metaAndAssetCtxs", "allMids", "metaAndAssetCtxs", "allMids"]


@pytest.mark.asyncio
async def test_concurrent_callers_share_one_fetch() -> None:
    transport = _Transport()
    clock = _Clock()
    http, service = _service(transport, clock)
    try:
        first, second = await asyncio.gather(service.snapshot(), service.snapshot())
    finally:
        await http.aclose()
    assert first is second
    assert transport.types == ["metaAndAssetCtxs", "allMids"]


@pytest.mark.asyncio
async def test_failed_refresh_returns_snapshot_younger_than_sixty_seconds() -> None:
    transport = _Transport()
    clock = _Clock()
    http, service = _service(transport, clock)
    try:
        first = await service.snapshot()
        transport.fail = True
        clock.now = 1_030.0
        stale = await service.snapshot()
    finally:
        await http.aclose()
    assert stale is first
    assert stale.fetched_at_ms == first.fetched_at_ms


@pytest.mark.asyncio
async def test_failed_refresh_of_old_snapshot_is_unavailable() -> None:
    transport = _Transport()
    clock = _Clock()
    http, service = _service(transport, clock)
    try:
        await service.snapshot()
        transport.fail = True
        clock.now = 1_090.0
        with pytest.raises(MarketDataUnavailable) as caught:
            await service.snapshot()
    finally:
        await http.aclose()
    assert str(caught.value) == ""
    assert "info down" not in str(caught.value)


@pytest.mark.asyncio
async def test_first_fetch_failure_is_unavailable_without_detail() -> None:
    transport = _Transport()
    transport.fail = True
    http, service = _service(transport, _Clock())
    try:
        with pytest.raises(MarketDataUnavailable) as caught:
            await service.snapshot()
    finally:
        await http.aclose()
    assert str(caught.value) == ""


def test_mainnet_client_is_refused() -> None:
    transport = _Transport()
    http = httpx.AsyncClient(transport=httpx.MockTransport(transport.handler))
    info = HyperliquidInfoClient(HyperliquidNetwork.MAINNET, http, random_source=lambda: 0.0)
    with pytest.raises(ValueError, match="testnet only"):
        MarketDataService(info)
