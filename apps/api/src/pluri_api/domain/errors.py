import re

_OPERATION = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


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
    """The request may or may not have reached the exchange.

    ``conclusive_after_ms`` is the absolute local epoch time in milliseconds
    after which a lookup by client id is conclusive. None means no such time
    was recorded.
    """

    code = "unknown_outcome"

    def __init__(self, message: str, conclusive_after_ms: int | None = None) -> None:
        if conclusive_after_ms is not None and (
            isinstance(conclusive_after_ms, bool)
            or not isinstance(conclusive_after_ms, int)
            or conclusive_after_ms < 0
        ):
            raise ValidationFailed("conclusive_after_ms must be a non-negative whole number")
        self.conclusive_after_ms = conclusive_after_ms
        super().__init__(message)


class ExchangeDown(TradingError):
    code = "exchange_down"


class NotSupported(TradingError):
    """The adapter does not implement this operation.

    The message is always ``{operation} is not supported``. The operation is a
    method name, so the message cannot carry a payload.
    """

    code = "not_supported"

    def __init__(self, operation: str) -> None:
        if not isinstance(operation, str) or _OPERATION.fullmatch(operation) is None:
            raise ValueError("operation must name a method")
        self.operation = operation
        super().__init__(f"{operation} is not supported")
