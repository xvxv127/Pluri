"""Hyperliquid reference prices. Fake info client. No network."""

from __future__ import annotations

import asyncio

import pytest
from tests.engine.helpers import default_instrument

from pluri_api.domain.models import Instrument
from pluri_api.exchanges.hyperliquid.reference_price import HyperliquidReferencePriceSource


class _Clock:
    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class _Info:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.delay = 0.0
        self.started = asyncio.Event()
        self.release: asyncio.Event | None = None
        self.meta_failures = 0
        self.meta = [
            {"universe": [{"name": "BTC"}, {"name": "ETH"}]},
            [{"oraclePx": "100"}, {"oraclePx": "200"}],
        ]
        self.mids = {"BTC": "100.5", "ETH": "200"}

    async def post_info(self, request_type: str, **params: object) -> object:
        del params
        self.calls.append(request_type)
        if request_type == "metaAndAssetCtxs":
            self.started.set()
            if self.release is not None:
                await self.release.wait()
            if self.meta_failures:
                self.meta_failures -= 1
                raise RuntimeError("meta fetch failed")
        if self.delay:
            await asyncio.sleep(self.delay)
        if request_type == "metaAndAssetCtxs":
            return self.meta
        if request_type == "allMids":
            return self.mids
        raise AssertionError("unexpected info request")


def _eth() -> Instrument:
    payload = default_instrument().model_dump()
    payload["canonical_symbol"] = "ETH-USD"
    payload["venue_symbol"] = "ETH"
    return Instrument.model_validate(payload)


@pytest.mark.asyncio
async def test_reads_oracle_and_mid_for_the_coin() -> None:
    info = _Info()
    source = HyperliquidReferencePriceSource(info, clock=_Clock())  # type: ignore[arg-type]
    prices = await source.prices_for(default_instrument())
    assert str(prices.oracle) == "100"
    assert str(prices.mid) == "100.5"
    assert info.calls == ["metaAndAssetCtxs", "allMids"]


@pytest.mark.asyncio
async def test_missing_coin_returns_no_price() -> None:
    info = _Info()
    source = HyperliquidReferencePriceSource(info, clock=_Clock())  # type: ignore[arg-type]
    missing = default_instrument().model_dump()
    missing["venue_symbol"] = "SOL"
    missing["canonical_symbol"] = "SOL-USD"
    prices = await source.prices_for(Instrument.model_validate(missing))
    assert prices.oracle is None
    assert prices.mid is None


@pytest.mark.asyncio
async def test_cache_reuses_meta_within_five_seconds() -> None:
    info = _Info()
    clock = _Clock(100.0)
    source = HyperliquidReferencePriceSource(info, clock=clock)  # type: ignore[arg-type]
    await source.prices_for(default_instrument())
    clock.now = 104.9
    await source.prices_for(_eth())
    assert info.calls.count("metaAndAssetCtxs") == 1
    clock.now = 105.0
    await source.prices_for(default_instrument())
    assert info.calls.count("metaAndAssetCtxs") == 2


@pytest.mark.asyncio
async def test_concurrent_callers_share_one_meta_fetch() -> None:
    info = _Info()
    info.delay = 0.05
    source = HyperliquidReferencePriceSource(info, clock=_Clock())  # type: ignore[arg-type]
    first, second = await asyncio.gather(
        source.prices_for(default_instrument()),
        source.prices_for(_eth()),
    )
    assert first.oracle is not None
    assert second.oracle is not None
    assert info.calls.count("metaAndAssetCtxs") == 1
    assert info.calls.count("allMids") == 2


async def _wait_until_meta_idle(source: HyperliquidReferencePriceSource) -> None:
    for _ in range(50):
        if source._meta_inflight is None:
            return
        await asyncio.sleep(0)
    raise AssertionError("meta fetch did not finish")


@pytest.mark.asyncio
async def test_cancelling_the_first_caller_does_not_cancel_the_shared_fetch() -> None:
    info = _Info()
    info.release = asyncio.Event()
    source = HyperliquidReferencePriceSource(info, clock=_Clock())  # type: ignore[arg-type]
    first = asyncio.create_task(source.prices_for(default_instrument()))
    await info.started.wait()
    second = asyncio.create_task(source.prices_for(_eth()))
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    info.release.set()
    prices = await second
    assert str(prices.oracle) == "200"
    assert info.calls.count("metaAndAssetCtxs") == 1


@pytest.mark.asyncio
async def test_after_every_caller_is_cancelled_the_next_caller_fetches_again() -> None:
    info = _Info()
    info.release = asyncio.Event()
    source = HyperliquidReferencePriceSource(info, clock=_Clock())  # type: ignore[arg-type]
    first = asyncio.create_task(source.prices_for(default_instrument()))
    await info.started.wait()
    second = asyncio.create_task(source.prices_for(_eth()))
    await asyncio.sleep(0)
    first.cancel()
    second.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    with pytest.raises(asyncio.CancelledError):
        await second
    info.release.set()
    await _wait_until_meta_idle(source)
    info.release = None
    prices = await source.prices_for(default_instrument())
    assert str(prices.oracle) == "100"
    assert info.calls.count("metaAndAssetCtxs") == 2


@pytest.mark.asyncio
async def test_failed_meta_fetch_is_retried_and_not_cached() -> None:
    info = _Info()
    info.meta_failures = 1
    source = HyperliquidReferencePriceSource(info, clock=_Clock())  # type: ignore[arg-type]
    with pytest.raises(RuntimeError):
        await source.prices_for(default_instrument())
    prices = await source.prices_for(default_instrument())
    assert str(prices.oracle) == "100"
    assert info.calls.count("metaAndAssetCtxs") == 2
