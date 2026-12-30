"""Sliding-window limiter. Over-limit hits are not stored."""

from pluri_api.rate_limit import SlidingWindowLimiter


class _Clock:
    def __init__(self) -> None:
        self.now_s = 1_000

    def __call__(self) -> int:
        return self.now_s


def test_rejected_hits_are_not_stored_and_retry_after_is_exact() -> None:
    clock = _Clock()
    limiter = SlidingWindowLimiter(clock)
    limit = 5
    window_s = 600
    for _ in range(limit):
        assert limiter.hit("user-one", limit, window_s) is None
    retry_after = limiter.hit("user-one", limit, window_s)
    assert retry_after is not None
    for _ in range(1000):
        again = limiter.hit("user-one", limit, window_s)
        assert again == retry_after
    assert len(limiter._hits["user-one"]) <= limit

    clock.now_s += retry_after - 1
    still = limiter.hit("user-one", limit, window_s)
    assert still is not None
    assert len(limiter._hits["user-one"]) <= limit

    clock.now_s += 1
    assert limiter.hit("user-one", limit, window_s) is None
    assert len(limiter._hits["user-one"]) <= limit
