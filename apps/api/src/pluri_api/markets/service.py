"""Read-only Hyperliquid testnet market snapshot. No keys and no /exchange calls.

Universe rows come from parse_universe. Oracle and mid reuse the reference-price
parsers. One process-wide snapshot is cached for 5 seconds. Concurrent callers
share one fetch. A failed refresh may return the last good snapshot when it is
younger than 60 seconds. After a failure, upstream is not called again for
10 seconds.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal

from pluri_api.domain.models import Instrument
from pluri_api.exchanges.hyperliquid.info_client import (
    HyperliquidInfoClient,
    HyperliquidNetwork,
)
from pluri_api.exchanges.hyperliquid.instruments import parse_universe
from pluri_api.exchanges.hyperliquid.reference_price import _mid_price, _oracle_price

Clock = Callable[[], float]
_CACHE_TTL_S = 5.0
_STALE_TTL_S = 60.0
_FAILURE_BACKOFF_S = 10.0
_EXCHANGE_CODE = "hyperliquid"
_ENVIRONMENT = "TESTNET"


class MarketDataUnavailable(Exception):
    """Market data cannot be served. The message carries no detail."""

    def __init__(self) -> None:
        super().__init__()


@dataclass(frozen=True)
class MarketRow:
    exchange_code: str
    environment: str
    symbol: str
    size_decimals: int
    max_leverage: int
    mid: Decimal | None
    oracle: Decimal | None
    tradable: bool


@dataclass(frozen=True)
class MarketSnapshot:
    fetched_at_ms: int
    markets: tuple[MarketRow, ...]
    instruments: tuple[Instrument, ...] = ()

    def instrument_for(self, symbol: str) -> Instrument | None:
        """Internal lookup. Instrument objects are never serialized."""
        for instrument in self.instruments:
            if instrument.venue_symbol == symbol:
                return instrument
        return None


class MarketDataService:
    """One shared Hyperliquid testnet snapshot for the API process."""

    def __init__(
        self,
        info: HyperliquidInfoClient,
        *,
        clock: Clock | None = None,
        cache_ttl_s: float = _CACHE_TTL_S,
        stale_ttl_s: float = _STALE_TTL_S,
        failure_backoff_s: float = _FAILURE_BACKOFF_S,
    ) -> None:
        if info.network is not HyperliquidNetwork.TESTNET:
            raise ValueError("market data is testnet only")
        self._info = info
        self._clock = clock if clock is not None else time.time
        self._cache_ttl_s = cache_ttl_s
        self._stale_ttl_s = stale_ttl_s
        self._failure_backoff_s = failure_backoff_s
        self._lock = asyncio.Lock()
        self._snapshot: MarketSnapshot | None = None
        self._fetched_at: float | None = None
        self._failed_at: float | None = None

    async def snapshot(self) -> MarketSnapshot:
        cached = self._fresh_enough()
        if cached is not None:
            return cached
        async with self._lock:
            cached = self._fresh_enough()
            if cached is not None:
                return cached
            if self._in_backoff():
                return self._stale_or_unavailable()
            try:
                fresh = await self._fetch()
            except asyncio.CancelledError:
                raise
            except Exception:
                self._failed_at = self._clock()
                return self._stale_or_unavailable()
            self._snapshot = fresh
            self._fetched_at = self._clock()
            self._failed_at = None
            return fresh

    def _in_backoff(self) -> bool:
        failed_at = self._failed_at
        if failed_at is None:
            return False
        return self._clock() - failed_at < self._failure_backoff_s

    def _stale_or_unavailable(self) -> MarketSnapshot:
        stale = self._stale_enough()
        if stale is not None:
            return stale
        raise MarketDataUnavailable()

    def _fresh_enough(self) -> MarketSnapshot | None:
        return self._aged_snapshot(self._cache_ttl_s)

    def _stale_enough(self) -> MarketSnapshot | None:
        return self._aged_snapshot(self._stale_ttl_s)

    def _aged_snapshot(self, max_age_s: float) -> MarketSnapshot | None:
        snapshot = self._snapshot
        fetched_at = self._fetched_at
        if snapshot is None or fetched_at is None:
            return None
        if self._clock() - fetched_at < max_age_s:
            return snapshot
        return None

    async def _fetch(self) -> MarketSnapshot:
        meta_and_ctxs = await self._info.post_info("metaAndAssetCtxs")
        mids = await self._info.post_info("allMids")
        if not isinstance(meta_and_ctxs, list) or len(meta_and_ctxs) < 1:
            raise MarketDataUnavailable()
        meta = meta_and_ctxs[0]
        if not isinstance(meta, dict):
            raise MarketDataUnavailable()
        rows = parse_universe(meta)
        markets = tuple(
            MarketRow(
                exchange_code=_EXCHANGE_CODE,
                environment=_ENVIRONMENT,
                symbol=item.instrument.venue_symbol,
                size_decimals=item.sz_decimals,
                max_leverage=item.instrument.max_leverage,
                mid=_mid_price(mids, item.instrument.venue_symbol),
                oracle=_oracle_price(meta_and_ctxs, item.instrument.venue_symbol),
                tradable=item.instrument.api_tradable,
            )
            for item in rows
        )
        fetched_at_ms = int(self._clock() * 1000)
        return MarketSnapshot(
            fetched_at_ms=fetched_at_ms,
            markets=markets,
            instruments=tuple(item.instrument for item in rows),
        )
