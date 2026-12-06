import pytest

from pluri_api.domain.errors import (
    AuthFailed,
    ExchangeDown,
    ExchangeRejected,
    InsufficientMargin,
    RateLimited,
    TradingError,
    UnknownOutcome,
    ValidationFailed,
)


@pytest.mark.parametrize(
    "error_type, code",
    [
        (ValidationFailed, "validation_failed"),
        (InsufficientMargin, "insufficient_margin"),
        (AuthFailed, "auth_failed"),
        (UnknownOutcome, "unknown_outcome"),
        (ExchangeDown, "exchange_down"),
    ],
)
def test_error_code_and_message(error_type: type[TradingError], code: str) -> None:
    error = error_type("order was not accepted")
    assert error.code == code
    assert error.message == "order was not accepted"
    assert str(error) == "order was not accepted"
    assert isinstance(error, TradingError)


def test_rate_limited_keeps_optional_retry_after() -> None:
    error = RateLimited("slow down", retry_after=2)
    assert error.code == "rate_limited"
    assert error.retry_after == 2
    waiting = RateLimited("slow down")
    assert waiting.retry_after is None
    with pytest.raises(ValueError):
        RateLimited("slow down", retry_after=-1)
    with pytest.raises(ValueError):
        RateLimited("slow down", retry_after=True)  # type: ignore[arg-type]


def test_exchange_rejected_keeps_exchange_text() -> None:
    error = ExchangeRejected("venue said no", exchange_code="2001", exchange_text="min size")
    assert error.code == "exchange_rejected"
    assert error.exchange_code == "2001"
    assert error.exchange_text == "min size"
    assert "min size" not in error.message
