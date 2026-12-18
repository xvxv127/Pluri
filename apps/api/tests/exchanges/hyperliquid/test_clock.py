"""Offline clock probe and skew guard. Fake transport and fake clock. No network."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from pluri_api.domain.errors import ExchangeDown, ValidationFailed
from pluri_api.exchanges.hyperliquid.clock import (
    PROBE_INFO_TYPE,
    PROBE_INFO_WEIGHT,
    TESTNET_INFO_URL,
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


@pytest.mark.parametrize(
    "date",
    [
        None,
        "not-a-date",
        "Wed, 21 Oct 2015 07:28:00",
        "Wed, 21 Oct 2015 07:28:00 +0100",
    ],
)
async def test_bad_date_headers_fail_closed(date: str | None) -> None:
    http = _http(_ok(date))
    try:
        with pytest.raises(ExchangeDown, match="exchange clock could not be measured") as caught:
            await probe_exchange_clock(http, _Clock(1000, 1000))
    finally:
        await http.aclose()
    assert caught.value.message == "exchange clock could not be measured"
    if date:
        assert date not in caught.value.message
        assert date not in str(caught.value)


async def test_non_200_fails_closed() -> None:
    http = _http(_ok(status=503))
    try:
        with pytest.raises(ExchangeDown, match="exchange clock could not be measured"):
            await probe_exchange_clock(http, _Clock(1, 2))
    finally:
        await http.aclose()


async def test_transport_error_fails_closed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    http = _http(handler)
    try:
        with pytest.raises(ExchangeDown, match="exchange clock could not be measured") as caught:
            await probe_exchange_clock(http, _Clock(1, 2))
    finally:
        await http.aclose()
    assert "offline" not in caught.value.message


async def test_timeout_fails_closed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.TimeoutException("slow", request=request)

    http = _http(handler)
    try:
        with pytest.raises(ExchangeDown, match="exchange clock could not be measured"):
            await probe_exchange_clock(http, _Clock(1, 2))
    finally:
        await http.aclose()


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
    async def probe() -> ExchangeClockReading:
        raise ExchangeDown("exchange clock could not be measured")

    guard = ClockSkewGuard(probe, _Clock(0))
    with pytest.raises(ExchangeDown, match="exchange clock could not be measured"):
        await guard.ensure_within_limit()
    assert guard.last_reading is None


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
