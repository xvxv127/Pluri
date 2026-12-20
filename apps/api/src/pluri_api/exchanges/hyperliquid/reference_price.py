"""Read-only Hyperliquid reference prices. No signing and no exchange writes.

Oracle comes from metaAndAssetCtxs. Mid comes from allMids. The meta reply
is cached for 5 seconds. Concurrent callers share one fetch.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from decimal import Decimal, InvalidOperation

from pluri_api.domain.models import Instrument
from pluri_api.engine.guardrails import ReferencePrices
from pluri_api.exchanges.hyperliquid.info_client import HyperliquidInfoClient

Clock = Callable[[], float]
_CACHE_TTL_S = 5.0


class HyperliquidReferencePriceSource:
    """Oracle and mid for one Hyperliquid perpetual. Uses the info client only."""

    def __init__(
        self,
        info: HyperliquidInfoClient,
        *,
        clock: Clock | None = None,
        cache_ttl_s: float = _CACHE_TTL_S,
    ) -> None:
        self._info = info
        self._clock = clock if clock is not None else time.time
        self._cache_ttl_s = cache_ttl_s
        self._meta: object | None = None
        self._meta_fetched_at: float | None = None
        self._meta_lock = asyncio.Lock()
        self._meta_inflight: asyncio.Task[tuple[object, float]] | None = None

    def _forget_meta_fetch(self, task: asyncio.Task[tuple[object, float]]) -> None:
        if self._meta_inflight is task:
            self._meta_inflight = None
        if not task.cancelled():
            task.exception()

    async def prices_for(self, instrument: Instrument) -> ReferencePrices:
        meta, meta_at = await self._meta_and_ctxs()
        mids = await self._info.post_info("allMids")
        mid_at = self._clock()
        return ReferencePrices(
            oracle=_oracle_price(meta, instrument.venue_symbol),
            mid=_mid_price(mids, instrument.venue_symbol),
            fetched_at=min(meta_at, mid_at),
        )

    async def _meta_and_ctxs(self) -> tuple[object, float]:
        async with self._meta_lock:
            now = self._clock()
            if (
                self._meta is not None
                and self._meta_fetched_at is not None
                and now - self._meta_fetched_at < self._cache_ttl_s
            ):
                return self._meta, self._meta_fetched_at
            task = self._meta_inflight
            if task is None or task.done():
                task = asyncio.create_task(self._fetch_meta())
                task.add_done_callback(self._forget_meta_fetch)
                self._meta_inflight = task
        payload, fetched_at = await asyncio.shield(task)
        async with self._meta_lock:
            self._meta = payload
            self._meta_fetched_at = fetched_at
        return payload, fetched_at

    async def _fetch_meta(self) -> tuple[object, float]:
        payload = await self._info.post_info("metaAndAssetCtxs")
        return payload, self._clock()


def _oracle_price(payload: object, venue_symbol: str) -> Decimal | None:
    if not isinstance(payload, list) or len(payload) < 2:
        return None
    meta, ctxs = payload[0], payload[1]
    if not isinstance(meta, dict) or not isinstance(ctxs, list):
        return None
    universe = meta.get("universe")
    if not isinstance(universe, list):
        return None
    for index, item in enumerate(universe):
        if not isinstance(item, dict) or item.get("name") != venue_symbol:
            continue
        if index >= len(ctxs) or not isinstance(ctxs[index], dict):
            return None
        return _positive_decimal(ctxs[index].get("oraclePx"))
    return None


def _mid_price(payload: object, venue_symbol: str) -> Decimal | None:
    if not isinstance(payload, dict):
        return None
    return _positive_decimal(payload.get(venue_symbol))


def _positive_decimal(value: object) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not parsed.is_finite() or parsed <= 0:
        return None
    return parsed
