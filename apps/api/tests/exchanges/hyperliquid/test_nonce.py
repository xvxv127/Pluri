"""Nonce manager. No network."""

import asyncio

import pytest

from pluri_api.domain.errors import ValidationFailed
from pluri_api.exchanges.hyperliquid.nonce import NonceManager


class _Clock:
    def __init__(self, now: int) -> None:
        self.now = now

    def __call__(self) -> int:
        return self.now


def test_same_millisecond_still_increases() -> None:
    clock = _Clock(1_700_000_000_000)
    manager = NonceManager(clock)
    first = manager.next("agent-a")
    second = manager.next("agent-a")
    assert first == 1_700_000_000_000
    assert second == first + 1


def test_backwards_clock_still_increases() -> None:
    clock = _Clock(1_700_000_000_100)
    manager = NonceManager(clock)
    first = manager.next("agent-a")
    clock.now = 1_700_000_000_000
    second = manager.next("agent-a")
    assert second == first + 1


def test_two_signers_are_independent() -> None:
    clock = _Clock(50)
    manager = NonceManager(clock)
    assert manager.next("agent-a") == 50
    assert manager.next("agent-b") == 50
    assert manager.next("agent-a") == 51
    assert manager.next("agent-b") == 51


@pytest.mark.asyncio
async def test_one_thousand_concurrent_calls_are_distinct_and_increasing() -> None:
    clock = _Clock(1_000)
    manager = NonceManager(clock)

    async def _one() -> int:
        return manager.next("agent-a")

    values = await asyncio.gather(*[_one() for _ in range(1000)])
    assert len(set(values)) == 1000
    assert values == sorted(values)
    assert values[0] == 1_000
    assert values[-1] == 1_999


def test_nonce_more_than_one_day_ahead_is_refused() -> None:
    clock = _Clock(1_000)
    manager = NonceManager(clock)
    manager._last["agent-a"] = 1_000 + 86_400_000
    with pytest.raises(ValidationFailed, match="nonce is more than one day ahead of the clock"):
        manager.next("agent-a")
