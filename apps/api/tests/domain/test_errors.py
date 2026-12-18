import pytest

from pluri_api.domain.errors import (
    AuthFailed,
    ExchangeDown,
    ExchangeRejected,
    InsufficientMargin,
    NotSupported,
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


def test_not_supported_names_the_operation() -> None:
    error = NotSupported("place_order")
    assert error.code == "not_supported"
    assert error.operation == "place_order"
    assert error.message == "place_order is not supported"
    assert str(error) == "place_order is not supported"
    assert isinstance(error, TradingError)
    with pytest.raises(ValueError):
        NotSupported("")
    with pytest.raises(ValueError):
        NotSupported("place order")
    with pytest.raises(ValueError):
        NotSupported("PlaceOrder")


def test_exchange_rejected_keeps_exchange_text() -> None:
    error = ExchangeRejected("venue said no", exchange_code="2001", exchange_text="min size")
    assert error.code == "exchange_rejected"
    assert error.exchange_code == "2001"
    assert error.exchange_text == "min size"
    assert "min size" not in error.message


def test_unknown_outcome_conclusive_after_ms_defaults_to_none() -> None:
    error = UnknownOutcome("order was not accepted")
    assert error.conclusive_after_ms is None


def test_unknown_outcome_keeps_conclusive_after_ms() -> None:
    error = UnknownOutcome("order was not accepted", conclusive_after_ms=1_700_000_000_000)
    assert error.conclusive_after_ms == 1_700_000_000_000
    zero = UnknownOutcome("order was not accepted", conclusive_after_ms=0)
    assert zero.conclusive_after_ms == 0


@pytest.mark.parametrize(
    "value",
    [True, False, -1, 1.5, "1000"],
)
def test_unknown_outcome_refuses_invalid_conclusive_after_ms(value: object) -> None:
    with pytest.raises(ValidationFailed, match="conclusive_after_ms must be a non-negative"):
        UnknownOutcome("order was not accepted", conclusive_after_ms=value)  # type: ignore[arg-type]


def test_unknown_outcome_str_and_repr_are_unchanged() -> None:
    plain = UnknownOutcome("order was not accepted")
    timed = UnknownOutcome("order was not accepted", conclusive_after_ms=10)
    assert str(plain) == "order was not accepted"
    assert str(timed) == "order was not accepted"
    assert repr(plain) == "UnknownOutcome('order was not accepted')"
    assert repr(timed) == "UnknownOutcome('order was not accepted')"
