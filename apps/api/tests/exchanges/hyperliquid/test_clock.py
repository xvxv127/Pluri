"""Offline clock probe and skew guard. Fake transport and fake clock. No network."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from pluri_api.domain.errors import ExchangeDown, ValidationFailed
from pluri_api.exchanges.hyperliquid.clock import (
    MAX_ROUND_TRIP_MS,
    PROBE_INFO_TYPE,
    PROBE_INFO_WEIGHT,
    TESTNET_INFO_URL,
    ClockProbeError,
    ClockProbeFailure,
    ClockSkewGuard,
    ExchangeClockReading,
    probe_exchange_clock,
)
from pluri_api.exchanges.hyperliquid.info_client import HyperliquidNetwork

_DATE = "Thu, 01 Jan 1970 00:00:02 GMT"
_DATE_MS = 2000
_HEADER_MARKER = "Wed, 21 Oct 2015 07:28:00 GMT"
_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "probe_hyperliquid_clock.py"


class _Clock:
    def __init__(self, *values: int) -> None:
        self._values = list(values)
        self.now = values[-1] if values else 0

    def __call__(self) -> int:
        if self._values:
            self.now = self._values.pop(0)
        return self.now


def _http(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _ok(date: str | None = _DATE, status: int = 200) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        headers = {} if date is None else {"Date": date}
        return httpx.Response(status, headers=headers, json={"BTC": "1"})

    return handler


async def test_valid_date_uses_the_request_midpoint() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, headers={"Date": _DATE}, json={})

    clock = _Clock(1000, 1400)
    http = _http(handler)
    try:
        reading = await probe_exchange_clock(http, clock)
    finally:
        await http.aclose()
    assert reading.offset_ms == _DATE_MS - 1200
    assert reading.round_trip_ms == 400
    assert reading.measured_at_ms == 1400
    assert len(seen) == 1
    assert str(seen[0].url) == TESTNET_INFO_URL
    assert seen[0].headers.get("Authorization") is None
    assert PROBE_INFO_TYPE == "allMids"
    assert PROBE_INFO_WEIGHT == 2
    assert b'"type":"allMids"' in seen[0].content or b'"type": "allMids"' in seen[0].content


def _assert_probe_error(
    caught: pytest.ExceptionInfo[ClockProbeError], reason: ClockProbeFailure
) -> None:
    assert isinstance(caught.value, ClockProbeError)
    assert caught.value.reason is reason
    assert caught.value.message == "exchange clock could not be measured"
    assert str(caught.value) == "exchange clock could not be measured"


@pytest.mark.parametrize(
    ("date", "reason"),
    [
        (None, ClockProbeFailure.NO_HEADER),
        ("", ClockProbeFailure.NO_HEADER),
        ("not-a-date", ClockProbeFailure.BAD_HEADER),
        ("Wed, 21 Oct 2015 07:28:00", ClockProbeFailure.BAD_HEADER),
        ("Wed, 21 Oct 2015 07:28:00 +0100", ClockProbeFailure.BAD_HEADER),
    ],
)
async def test_bad_date_headers_fail_closed(
    date: str | None, reason: ClockProbeFailure
) -> None:
    http = _http(_ok(date))
    try:
        with pytest.raises(ClockProbeError, match="exchange clock could not be measured") as caught:
            await probe_exchange_clock(http, _Clock(1000, 1000))
    finally:
        await http.aclose()
    _assert_probe_error(caught, reason)
    if date:
        assert date not in caught.value.message
        assert date not in str(caught.value)


async def test_non_200_fails_closed() -> None:
    http = _http(_ok(status=503))
    try:
        with pytest.raises(ClockProbeError, match="exchange clock could not be measured") as caught:
            await probe_exchange_clock(http, _Clock(1, 2))
    finally:
        await http.aclose()
    _assert_probe_error(caught, ClockProbeFailure.HTTP_STATUS)


async def test_transport_error_fails_closed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    http = _http(handler)
    try:
        with pytest.raises(ClockProbeError, match="exchange clock could not be measured") as caught:
            await probe_exchange_clock(http, _Clock(1, 2))
    finally:
        await http.aclose()
    _assert_probe_error(caught, ClockProbeFailure.TRANSPORT)
    assert "offline" not in caught.value.message


async def test_timeout_fails_closed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.TimeoutException("slow", request=request)

    http = _http(handler)
    try:
        with pytest.raises(ClockProbeError, match="exchange clock could not be measured") as caught:
            await probe_exchange_clock(http, _Clock(1, 2))
    finally:
        await http.aclose()
    _assert_probe_error(caught, ClockProbeFailure.TRANSPORT)


@pytest.mark.parametrize(
    ("send_ms", "receive_ms", "accepted"),
    [
        (1000, 1000 + MAX_ROUND_TRIP_MS, True),
        (1000, 1000 + MAX_ROUND_TRIP_MS + 1, False),
    ],
)
async def test_round_trip_cap(send_ms: int, receive_ms: int, accepted: bool) -> None:
    http = _http(_ok())
    try:
        if accepted:
            reading = await probe_exchange_clock(http, _Clock(send_ms, receive_ms))
            assert reading.round_trip_ms == MAX_ROUND_TRIP_MS
        else:
            with pytest.raises(
                ClockProbeError, match="exchange clock could not be measured"
            ) as caught:
                await probe_exchange_clock(http, _Clock(send_ms, receive_ms))
            _assert_probe_error(caught, ClockProbeFailure.SLOW_REPLY)
    finally:
        await http.aclose()


@pytest.mark.parametrize(
    "clock",
    [
        _Clock(True, 2),
        _Clock(1, False),
        _Clock(5, 4),
    ],
)
async def test_bad_local_clock_fails_closed(clock: _Clock) -> None:
    http = _http(_ok())
    try:
        with pytest.raises(ClockProbeError, match="exchange clock could not be measured") as caught:
            await probe_exchange_clock(http, clock)
    finally:
        await http.aclose()
    _assert_probe_error(caught, ClockProbeFailure.BAD_LOCAL_CLOCK)


async def test_mainnet_is_refused() -> None:
    http = _http(_ok())
    try:
        with pytest.raises(ValidationFailed, match="testnet only"):
            await probe_exchange_clock(http, _Clock(1, 2), HyperliquidNetwork.MAINNET)
    finally:
        await http.aclose()


async def test_probe_sends_exactly_one_request() -> None:
    seen = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal seen
        seen += 1
        return httpx.Response(200, headers={"Date": _DATE}, json={})

    http = _http(handler)
    try:
        await probe_exchange_clock(http, _Clock(1000, 1000))
    finally:
        await http.aclose()
    assert seen == 1


def _reading(offset_ms: int, measured_at_ms: int = 0) -> ExchangeClockReading:
    return ExchangeClockReading(
        offset_ms=offset_ms,
        round_trip_ms=0,
        measured_at_ms=measured_at_ms,
    )


@pytest.mark.parametrize("offset_ms", [0, 2000, -2000])
async def test_guard_accepts_offsets_inside_the_limit(offset_ms: int) -> None:
    async def probe() -> ExchangeClockReading:
        return _reading(offset_ms)

    guard = ClockSkewGuard(probe, _Clock(0))
    await guard.ensure_within_limit()
    assert guard.last_reading is not None
    assert guard.last_reading.offset_ms == offset_ms


@pytest.mark.parametrize("offset_ms", [2001, -2001])
async def test_guard_refuses_offsets_outside_the_limit(offset_ms: int) -> None:
    calls = 0

    async def probe() -> ExchangeClockReading:
        nonlocal calls
        calls += 1
        return _reading(offset_ms)

    guard = ClockSkewGuard(probe, _Clock(0))
    with pytest.raises(ValidationFailed, match="allowed limit"):
        await guard.ensure_within_limit()
    with pytest.raises(ValidationFailed, match="allowed limit"):
        await guard.ensure_within_limit()
    assert calls == 2


async def test_unmeasurable_probe_fails_closed() -> None:
    calls = 0

    async def probe() -> ExchangeClockReading:
        nonlocal calls
        calls += 1
        raise ClockProbeError(ClockProbeFailure.TRANSPORT)

    guard = ClockSkewGuard(probe, _Clock(0))
    with pytest.raises(ExchangeDown, match="exchange clock could not be measured"):
        await guard.ensure_within_limit()
    assert guard.last_reading is None
    with pytest.raises(ExchangeDown, match="exchange clock could not be measured"):
        await guard.ensure_within_limit()
    assert calls == 2


async def test_reading_is_reused_inside_max_age_and_remeasured_after() -> None:
    calls = 0
    clock = _Clock(0)

    async def probe() -> ExchangeClockReading:
        nonlocal calls
        calls += 1
        return _reading(0, measured_at_ms=clock.now)

    guard = ClockSkewGuard(probe, clock, max_age_ms=60000)
    await guard.ensure_within_limit()
    clock.now = 59999
    await guard.ensure_within_limit()
    assert calls == 1
    clock.now = 60000
    await guard.ensure_within_limit()
    assert calls == 2


async def test_concurrent_callers_share_one_probe() -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def probe() -> ExchangeClockReading:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return _reading(0)

    guard = ClockSkewGuard(probe, _Clock(0))
    first = asyncio.create_task(guard.ensure_within_limit())
    await started.wait()
    second = asyncio.create_task(guard.ensure_within_limit())
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(first, second)
    assert calls == 1


async def test_cancelling_one_of_two_callers_does_not_cancel_the_probe() -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def probe() -> ExchangeClockReading:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return _reading(0)

    guard = ClockSkewGuard(probe, _Clock(0))
    first = asyncio.create_task(guard.ensure_within_limit())
    await started.wait()
    second = asyncio.create_task(guard.ensure_within_limit())
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    release.set()
    await second
    assert calls == 1
    assert guard.last_reading is not None
    assert guard.last_reading.offset_ms == 0


async def test_after_cancellation_a_later_call_starts_a_fresh_probe() -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def probe() -> ExchangeClockReading:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return _reading(0, measured_at_ms=0)

    guard = ClockSkewGuard(probe, _Clock(0))
    first = asyncio.create_task(guard.ensure_within_limit())
    await started.wait()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    release.set()
    inflight = guard._inflight
    if inflight is not None:
        await inflight
    await asyncio.sleep(0)
    assert guard._inflight is None
    assert guard.last_reading is None
    await guard.ensure_within_limit()
    assert calls == 2


async def test_cancelling_all_callers_leaves_no_pending_probe() -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def probe() -> ExchangeClockReading:
        started.set()
        await release.wait()
        return _reading(0)

    guard = ClockSkewGuard(probe, _Clock(0))
    first = asyncio.create_task(guard.ensure_within_limit())
    await started.wait()
    second = asyncio.create_task(guard.ensure_within_limit())
    await asyncio.sleep(0)
    first.cancel()
    second.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    with pytest.raises(asyncio.CancelledError):
        await second
    release.set()
    inflight = guard._inflight
    if inflight is not None:
        await inflight
    await asyncio.sleep(0)
    assert guard._inflight is None
    pending = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
    assert pending == []


@pytest.mark.parametrize(
    ("max_skew_ms", "max_age_ms"),
    [
        (0, 60000),
        (-1, 60000),
        (True, 60000),
        (2000.0, 60000),
        (2000, 0),
        (2000, -1),
        (2000, False),
        (2000, 60000.0),
    ],
)
def test_guard_constructor_requires_positive_ints(
    max_skew_ms: object, max_age_ms: object
) -> None:
    async def probe() -> ExchangeClockReading:
        return _reading(0)

    with pytest.raises(ValidationFailed, match="positive whole number"):
        ClockSkewGuard(
            probe,
            _Clock(0),
            max_skew_ms=max_skew_ms,  # type: ignore[arg-type]
            max_age_ms=max_age_ms,  # type: ignore[arg-type]
        )


async def test_rejected_reading_is_not_cached_as_success() -> None:
    offsets = [2001, 0]
    calls = 0

    async def probe() -> ExchangeClockReading:
        nonlocal calls
        value = offsets[calls]
        calls += 1
        return _reading(value)

    guard = ClockSkewGuard(probe, _Clock(0))
    with pytest.raises(ValidationFailed):
        await guard.ensure_within_limit()
    await guard.ensure_within_limit()
    assert calls == 2
    assert guard.last_reading is not None
    assert guard.last_reading.offset_ms == 0


async def test_error_messages_never_contain_header_text() -> None:
    http = _http(_ok(_HEADER_MARKER, status=500))
    try:
        with pytest.raises(ExchangeDown) as caught:
            await probe_exchange_clock(http, _Clock(1, 2))
    finally:
        await http.aclose()
    assert _HEADER_MARKER not in caught.value.message
    assert _HEADER_MARKER not in str(caught.value)
    assert _HEADER_MARKER not in repr(caught.value)


def test_probe_script_has_no_key_handling_and_hardcodes_testnet() -> None:
    text = _SCRIPT.read_text(encoding="utf-8")
    lowered = text.lower()
    assert "private" not in lowered
    assert "secretstr" not in lowered
    assert ".env" not in lowered
    assert "api_key" not in lowered
    assert "https://api.hyperliquid-testnet.xyz/info" in text
    assert "https://api.hyperliquid.xyz" not in text
    assert "probe_failed" in text
    assert "header_present no" not in text
    assert "header_present yes" in text
    assert "offset_ms" in text
    assert "round_trip_ms" in text
    assert "WITHIN_LIMIT" in text
    assert "OUTSIDE_LIMIT" in text
