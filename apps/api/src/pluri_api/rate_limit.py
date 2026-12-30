"""In-memory sliding-window rate limit. No request values are logged."""

from __future__ import annotations

import threading
from collections.abc import Callable

Clock = Callable[[], int]


class SlidingWindowLimiter:
    """Count attempts in a sliding window. Idle keys are dropped."""

    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._hits: dict[str, list[int]] = {}

    def hit(self, key: str, limit: int, window_s: int) -> int | None:
        """Record an accepted attempt. Over-limit hits are not stored."""
        now_s = self._clock()
        with self._lock:
            self._drop_idle(now_s, window_s)
            stamps = [stamp for stamp in self._hits.get(key, []) if now_s - stamp < window_s]
            if len(stamps) >= limit:
                if stamps:
                    self._hits[key] = stamps
                oldest = stamps[0]
                retry_after = window_s - (now_s - oldest)
                if retry_after < 1:
                    return 1
                return retry_after
            stamps.append(now_s)
            self._hits[key] = stamps
            return None

    def _drop_idle(self, now_s: int, window_s: int) -> None:
        stale = [
            key
            for key, stamps in self._hits.items()
            if not stamps or now_s - stamps[-1] >= window_s
        ]
        for key in stale:
            del self._hits[key]
