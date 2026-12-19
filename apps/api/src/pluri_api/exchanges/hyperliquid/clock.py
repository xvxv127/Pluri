"""Hyperliquid exchange clock probe and skew guard. Testnet only. No key.

The Date header is stamped somewhere inside the round trip, so the midpoint
has up to half the round trip of extra uncertainty. The raw offset, Date
minus the local midpoint, of a perfect clock lies in about (-1000, 0] ms
because Date is truncated to whole seconds. The worst case for an exchange
clock behind the local one is about 2 s plus 1 s, half of the capped round
trip, which is 3 s. That still keeps the exchange past the signed expiry at
the local deadline + 10 s, at least deadline + 7 s. An exchange clock ahead
of ours is harmless for that rule.

The Date header as the clock source was CONFIRMED on testnet on 2026-12-18.
Mainnet is still unverified.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from email.utils import parsedate_to_datetime
from enum import StrEnum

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
MAX_ROUND_TRIP_MS = 2000
_TIMEOUT_SECONDS = 10.0
_UNMEASURED = "exchange clock could not be measured"
_SKEW = "local clock differs from the exchange clock by more than the allowed limit"


class ClockProbeFailure(StrEnum):
    """Why a clock probe could not produce a reading."""

    NO_HEADER = "NO_HEADER"
    BAD_HEADER = "BAD_HEADER"
    HTTP_STATUS = "HTTP_STATUS"
    TRANSPORT = "TRANSPORT"
    SLOW_REPLY = "SLOW_REPLY"
    BAD_LOCAL_CLOCK = "BAD_LOCAL_CLOCK"


class ClockProbeError(ExchangeDown):
    """The exchange clock could not be measured. The message never carries venue text."""

    def __init__(self, reason: ClockProbeFailure) -> None:
        self.reason = reason
        super().__init__(_UNMEASURED)


class ExchangeClockReading(DomainModel):
    """One clock comparison. offset_ms is exchange minus local, at the request midpoint."""

    offset_ms: int
    round_trip_ms: int
    measured_at_ms: int


def _positive_ms(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValidationFailed(f"{name} must be a positive whole number")
    return value


def _probe_ms(clock: Clock) -> int:
    now = clock()
    if isinstance(now, bool) or not isinstance(now, int):
        raise ClockProbeError(ClockProbeFailure.BAD_LOCAL_CLOCK)
    return now


def _guard_ms(clock: Clock) -> int:
    now = clock()
    if isinstance(now, bool) or not isinstance(now, int):
        raise ValidationFailed("clock probe clock is invalid")
    return now


def _exchange_ms(header: str | None) -> int:
    if header is None or header == "":
        raise ClockProbeError(ClockProbeFailure.NO_HEADER)
    try:
        parsed = parsedate_to_datetime(header)
    except (TypeError, ValueError, IndexError, OverflowError):
        raise ClockProbeError(ClockProbeFailure.BAD_HEADER) from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ClockProbeError(ClockProbeFailure.BAD_HEADER)
    if parsed.utcoffset() != timedelta(0):
        raise ClockProbeError(ClockProbeFailure.BAD_HEADER)
    return int(parsed.timestamp() * 1000)


async def probe_exchange_clock(
    http: httpx.AsyncClient,
    clock: Clock,
    network: HyperliquidNetwork = HyperliquidNetwork.TESTNET,
) -> ExchangeClockReading:
    """Send one unauthenticated testnet info request and read only the Date header.

    Never retries. Missing, malformed or naive Date, any transport error,
    timeout, non-200 or a round trip above MAX_ROUND_TRIP_MS raises
    ClockProbeError with a fixed message.
    """
    if network is HyperliquidNetwork.MAINNET:
        raise ValidationFailed("hyperliquid clock probe is testnet only")
    if network is not HyperliquidNetwork.TESTNET:
        raise ValidationFailed("hyperliquid network is not supported")
    send_ms = _probe_ms(clock)
    try:
        response = await http.post(
            TESTNET_INFO_URL,
            json={"type": PROBE_INFO_TYPE},
            timeout=_TIMEOUT_SECONDS,
        )
    except httpx.TimeoutException:
        raise ClockProbeError(ClockProbeFailure.TRANSPORT) from None
    except httpx.TransportError:
        raise ClockProbeError(ClockProbeFailure.TRANSPORT) from None
    receive_ms = _probe_ms(clock)
    if response.status_code != 200:
        raise ClockProbeError(ClockProbeFailure.HTTP_STATUS)
    exchange_ms = _exchange_ms(response.headers.get("Date"))
    if receive_ms < send_ms:
        raise ClockProbeError(ClockProbeFailure.BAD_LOCAL_CLOCK)
    round_trip_ms = receive_ms - send_ms
    if round_trip_ms > MAX_ROUND_TRIP_MS:
        raise ClockProbeError(ClockProbeFailure.SLOW_REPLY)
    midpoint_ms = (send_ms + receive_ms) // 2
    return ExchangeClockReading(
        offset_ms=exchange_ms - midpoint_ms,
        round_trip_ms=round_trip_ms,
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
        self._max_skew_ms = _positive_ms(max_skew_ms, "max_skew_ms")
        self._max_age_ms = _positive_ms(max_age_ms, "max_age_ms")
        self._lock = asyncio.Lock()
        self._inflight: asyncio.Task[ExchangeClockReading] | None = None
        self._accepted: ExchangeClockReading | None = None
        self.last_reading: ExchangeClockReading | None = None

    def _fresh(self, reading: ExchangeClockReading | None) -> bool:
        if reading is None:
            return False
        age = _guard_ms(self._clock) - reading.measured_at_ms
        return 0 <= age < self._max_age_ms

    def _forget(self, task: asyncio.Task[ExchangeClockReading]) -> None:
        if self._inflight is task:
            self._inflight = None
        if not task.cancelled():
            task.exception()

    async def ensure_within_limit(self) -> None:
        """Reuse a young accepted reading, or run one shared probe. Fail closed."""
        if self._fresh(self._accepted):
            return
        async with self._lock:
            if self._fresh(self._accepted):
                return
            if self._inflight is None or self._inflight.done():
                task = asyncio.create_task(self._probe())
                task.add_done_callback(self._forget)
                self._inflight = task
            else:
                task = self._inflight
        reading = await asyncio.shield(task)
        async with self._lock:
            self.last_reading = reading
            if abs(reading.offset_ms) > self._max_skew_ms:
                self._accepted = None
                raise ValidationFailed(_SKEW)
            self._accepted = reading
