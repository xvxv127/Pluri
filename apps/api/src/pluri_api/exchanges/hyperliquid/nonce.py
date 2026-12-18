"""Per-signer Hyperliquid nonces. No network and no private key.

The exchange also requires each nonce to be within T minus 2 days and above
the smallest of the 100 highest nonces it has stored for that signer. This
manager only keeps the local counter strictly increasing and refuses a nonce
more than 1 day above the clock.
"""

from __future__ import annotations

import time
from collections.abc import Callable

from pluri_api.domain.errors import ValidationFailed

_ONE_DAY_MS = 86_400_000

Clock = Callable[[], int]


class NonceManager:
    """Hand out a strictly increasing millisecond nonce for each signer label."""

    def __init__(self, clock: Clock | None = None) -> None:
        self._clock = clock if clock is not None else _now_ms
        self._last: dict[str, int] = {}

    def next(self, signer: str) -> int:
        """Return max(now_ms, last + 1) for this signer.

        There is no await between the read and the write, so concurrent
        asyncio tasks on one event loop cannot interleave inside this method.
        """
        if not isinstance(signer, str) or signer == "":
            raise ValidationFailed("nonce signer is invalid")
        now = self._clock()
        if isinstance(now, bool) or not isinstance(now, int) or now < 0:
            raise ValidationFailed("nonce clock is invalid")
        previous = self._last.get(signer)
        nonce = now if previous is None else max(now, previous + 1)
        if nonce > now + _ONE_DAY_MS:
            raise ValidationFailed("nonce is more than one day ahead of the clock")
        self._last[signer] = nonce
        return nonce


def _now_ms() -> int:
    return time.time_ns() // 1_000_000
