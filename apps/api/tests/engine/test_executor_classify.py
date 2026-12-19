"""place_order error classification. No store and no exchange."""

import asyncio

import pytest

from pluri_api.domain.errors import (
    AuthFailed,
    ExchangeDown,
    ExchangeRejected,
    InsufficientMargin,
    NotSupported,
    RateLimited,
    UnknownOutcome,
    ValidationFailed,
)
from pluri_api.engine.executor import ExecutorConfig, PlaceClass, classify_place_error
from pluri_api.exchanges.hyperliquid.adapter import (
    _CONCLUSIVE_AFTER_MS,
    _EXPIRES_AFTER_MS,
)


class OtherError(Exception):
    """A non-TradingError failure used only by this test."""


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (ExchangeRejected("no", "E1", "secret-text"), PlaceClass.REJECTED),
        (InsufficientMargin("no"), PlaceClass.REJECTED),
        (AuthFailed("no"), PlaceClass.REJECTED),
        (NotSupported("place_order"), PlaceClass.NOT_SENT),
        (ValidationFailed("no"), PlaceClass.NOT_SENT),
        (ExchangeDown("no"), PlaceClass.NOT_SENT),
        (RateLimited("no"), PlaceClass.UNCLEAR),
        (UnknownOutcome("no"), PlaceClass.UNCLEAR),
        (TimeoutError(), PlaceClass.UNCLEAR),
        (asyncio.TimeoutError(), PlaceClass.UNCLEAR),  # noqa: UP041
        (RuntimeError("boom"), PlaceClass.UNCLEAR),
        (OtherError("boom"), PlaceClass.UNCLEAR),
    ],
)
def test_classify_place_error(exc: BaseException, expected: PlaceClass) -> None:
    assert classify_place_error(exc) is expected


def test_unclear_margin_matches_hyperliquid_private_constants() -> None:
    assert _EXPIRES_AFTER_MS + _CONCLUSIVE_AFTER_MS == ExecutorConfig().unclear_margin_ms
    assert ExecutorConfig().unclear_margin_ms == 18_000
    assert ExecutorConfig().start_slack_ms == 5_000
    assert ExecutorConfig().start_slack_ms != ExecutorConfig().unclear_margin_ms
