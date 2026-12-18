"""Hyperliquid exchange clock probe and skew guard. Testnet only. No key.

The Date header has 1 second resolution, so offset_ms carries up to about
1 second of uncertainty. The guard limit of 2 seconds therefore leaves a
real worst case of about 3 seconds, which still keeps the exchange clock
past the signed expiry at the conclusive deadline: deadline + 10 seconds
local means at least deadline + 7 seconds exchange.

The Date header as the clock source is VERIFY until a live probe has run.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from email.utils import parsedate_to_datetime

import httpx

from pluri_api.domain.errors import ExchangeDown, ValidationFailed
from pluri_api.domain.models import DomainModel
from pluri_api.exchanges.hyperliquid.exchange_client import TESTNET_EXCHANGE_URL
from pluri_api.exchanges.hyperliquid.info_client import HyperliquidNetwork, info_weight

Clock = Callable[[], int]
Probe = Callable[[], Awaitable["ExchangeClockReading"]]

# Cheapest unauthenticated info type already used by this package. Weight 2.
PROBE_INFO_TYPE = "allMids"
PROBE_INFO_WEIGHT = info_weight(PROBE_INFO_TYPE)
TESTNET_INFO_URL = TESTNET_EXCHANGE_URL.removesuffix("/exchange") + "/info"
_TIMEOUT_SECONDS = 10.0
_UNMEASURED = "exchange clock could not be measured"
_SKEW = "local clock differs from the exchange clock by more than the allowed limit"


class ExchangeClockReading(DomainModel):
    """One clock comparison. offset_ms is exchange minus local, at the request midpoint."""

    offset_ms: int
    round_trip_ms: int
    measured_at_ms: int


def _require_ms(clock: Clock) -> int:
    now = clock()
    if isinstance(now, bool) or not isinstance(now, int):
        raise ValidationFailed("clock probe clock is invalid")
    return now


def _exchange_ms(header: str | None) -> int:
    if header is None or header == "":
        raise ExchangeDown(_UNMEASURED)
    try:
        parsed = parsedate_to_datetime(header)
    except (TypeError, ValueError, IndexError, OverflowError):
        raise ExchangeDown(_UNMEASURED) from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ExchangeDown(_UNMEASURED)
    if parsed.utcoffset() != timedelta(0):
        raise ExchangeDown(_UNMEASURED)
    return int(parsed.timestamp() * 1000)


async def probe_exchange_clock(
    http: httpx.AsyncClient,
    clock: Clock,
    network: HyperliquidNetwork = HyperliquidNetwork.TESTNET,
) -> ExchangeClockReading:
    """Send one unauthenticated testnet info request and read only the Date header.

    Never retries. Missing, malformed or naive Date, any transport error,
    timeout or non-200 raises ExchangeDown with a fixed message.
    """
    if network is HyperliquidNetwork.MAINNET:
        raise ValidationFailed("hyperliquid clock probe is testnet only")
    if network is not HyperliquidNetwork.TESTNET:
        raise ValidationFailed("hyperliquid network is not supported")
    send_ms = _require_ms(clock)
    try:
        response = await http.post(
            TESTNET_INFO_URL,
            json={"type": PROBE_INFO_TYPE},
            timeout=_TIMEOUT_SECONDS,
        )
    except httpx.TimeoutException:
        raise ExchangeDown(_UNMEASURED) from None
    except httpx.TransportError:
        raise ExchangeDown(_UNMEASURED) from None
    receive_ms = _require_ms(clock)
    if response.status_code != 200:
        raise ExchangeDown(_UNMEASURED)
    exchange_ms = _exchange_ms(response.headers.get("Date"))
    if receive_ms < send_ms:
        raise ExchangeDown(_UNMEASURED)
    midpoint_ms = (send_ms + receive_ms) // 2
    return ExchangeClockReading(
        offset_ms=exchange_ms - midpoint_ms,
        round_trip_ms=receive_ms - send_ms,
        measured_at_ms=receive_ms,
    )


class ClockSkewGuard:
    """Refuse placement when the local clock cannot be shown to match the exchange."""

    def __init__(
        self,
        probe: Probe,
        clock: Clock,
        max_skew_ms: int = 2000,
        max_age_ms: int = 60000,
    ) -> None:
        self._probe = probe
        self._clock = clock
        self._max_skew_ms = max_skew_ms
        self._max_age_ms = max_age_ms
        self._lock = asyncio.Lock()
        self._inflight: asyncio.Task[ExchangeClockReading] | None = None
        self._accepted: ExchangeClockReading | None = None
        self.last_reading: ExchangeClockReading | None = None

    def _fresh(self, reading: ExchangeClockReading | None) -> bool:
        if reading is None:
            return False
        age = _require_ms(self._clock) - reading.measured_at_ms
        return 0 <= age < self._max_age_ms

    async def ensure_within_limit(self) -> None:
        """Reuse a young accepted reading, or run one shared probe. Fail closed."""
        if self._fresh(self._accepted):
            return
        async with self._lock:
            if self._fresh(self._accepted):
                return
            if self._inflight is None:
                self._inflight = asyncio.create_task(self._probe())
            task = self._inflight
        try:
            reading = await task
        except Exception:
            async with self._lock:
                if self._inflight is task:
                    self._inflight = None
            raise
        async with self._lock:
            if self._inflight is task:
                self._inflight = None
            self.last_reading = reading
            if abs(reading.offset_ms) > self._max_skew_ms:
                self._accepted = None
                raise ValidationFailed(_SKEW)
            self._accepted = reading
