class TradingError(Exception):
    """Base error for trading decisions. The message must never contain a secret."""

    code = "trading_error"

    def __init__(self, message: str) -> None:
        if not isinstance(message, str) or message == "":
            raise ValueError("message is required")
        self.message = message
        super().__init__(message)


class ValidationFailed(TradingError):
    code = "validation_failed"


class InsufficientMargin(TradingError):
    code = "insufficient_margin"


class RateLimited(TradingError):
    code = "rate_limited"

    def __init__(self, message: str, retry_after: int | None = None) -> None:
        if retry_after is not None and (
            isinstance(retry_after, bool) or not isinstance(retry_after, int) or retry_after < 0
        ):
            raise ValueError("retry_after must be a non-negative whole number of seconds")
        self.retry_after = retry_after
        super().__init__(message)


class AuthFailed(TradingError):
    code = "auth_failed"


class ExchangeRejected(TradingError):
    code = "exchange_rejected"

    def __init__(self, message: str, exchange_code: str, exchange_text: str) -> None:
        self.exchange_code = exchange_code
        self.exchange_text = exchange_text
        super().__init__(message)


class UnknownOutcome(TradingError):
    """The request may or may not have reached the exchange."""

    code = "unknown_outcome"


class ExchangeDown(TradingError):
    code = "exchange_down"
