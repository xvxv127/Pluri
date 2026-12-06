from enum import StrEnum

from pluri_api.domain.errors import TradingError


class LegStatus(StrEnum):
    PENDING = "PENDING"
    VALIDATED = "VALIDATED"
    SUBMITTING = "SUBMITTING"
    ACCEPTED = "ACCEPTED"
    REJECTED = "REJECTED"
    UNKNOWN = "UNKNOWN"
    OPEN = "OPEN"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"
    FAILED = "FAILED"


class RequestStatus(StrEnum):
    ALL_FILLED = "ALL_FILLED"
    PARTIAL = "PARTIAL"
    ALL_FAILED = "ALL_FAILED"
    IN_PROGRESS = "IN_PROGRESS"


class InvalidTransition(TradingError):
    code = "invalid_transition"

    def __init__(self, current: LegStatus, new: LegStatus) -> None:
        self.current = current
        self.new = new
        super().__init__(f"cannot move from {current.value} to {new.value}")


_ALLOWED: dict[LegStatus, frozenset[LegStatus]] = {
    LegStatus.PENDING: frozenset({LegStatus.VALIDATED, LegStatus.FAILED}),
    LegStatus.VALIDATED: frozenset({LegStatus.SUBMITTING, LegStatus.FAILED}),
    LegStatus.SUBMITTING: frozenset(
        {LegStatus.ACCEPTED, LegStatus.REJECTED, LegStatus.UNKNOWN, LegStatus.FAILED}
    ),
    LegStatus.ACCEPTED: frozenset(
        {
            LegStatus.OPEN,
            LegStatus.PARTIALLY_FILLED,
            LegStatus.FILLED,
            LegStatus.CANCELLED,
            LegStatus.EXPIRED,
            LegStatus.REJECTED,
        }
    ),
    LegStatus.UNKNOWN: frozenset(
        {
            LegStatus.ACCEPTED,
            LegStatus.OPEN,
            LegStatus.PARTIALLY_FILLED,
            LegStatus.FILLED,
            LegStatus.REJECTED,
            LegStatus.CANCELLED,
            LegStatus.EXPIRED,
            LegStatus.FAILED,
        }
    ),
    LegStatus.OPEN: frozenset(
        {
            LegStatus.PARTIALLY_FILLED,
            LegStatus.FILLED,
            LegStatus.CANCELLED,
            LegStatus.EXPIRED,
        }
    ),
    LegStatus.PARTIALLY_FILLED: frozenset(
        {
            LegStatus.PARTIALLY_FILLED,
            LegStatus.FILLED,
            LegStatus.CANCELLED,
            LegStatus.EXPIRED,
        }
    ),
    LegStatus.REJECTED: frozenset(),
    LegStatus.FILLED: frozenset(),
    LegStatus.CANCELLED: frozenset(),
    LegStatus.EXPIRED: frozenset(),
    LegStatus.FAILED: frozenset(),
}

_TERMINAL = frozenset(
    {
        LegStatus.REJECTED,
        LegStatus.FILLED,
        LegStatus.CANCELLED,
        LegStatus.EXPIRED,
        LegStatus.FAILED,
    }
)
_FAILURES = frozenset(
    {
        LegStatus.FAILED,
        LegStatus.REJECTED,
        LegStatus.CANCELLED,
        LegStatus.EXPIRED,
    }
)
_FILL_PROGRESS = frozenset({LegStatus.FILLED, LegStatus.PARTIALLY_FILLED})


def transition(current: LegStatus, new: LegStatus) -> LegStatus:
    if new not in _ALLOWED[current]:
        raise InvalidTransition(current, new)
    return new


def is_terminal(status: LegStatus) -> bool:
    return status in _TERMINAL


def derive_request_status(leg_statuses: list[LegStatus] | tuple[LegStatus, ...]) -> RequestStatus:
    """Summarise every leg. A non-terminal leg still in flight means in progress.

    A mix of fills (filled or partially filled) and failures
    (failed, rejected, cancelled, or expired), with nothing still in flight
    except a partial fill, is partial.
    """
    if len(leg_statuses) == 0:
        raise ValueError("at least one leg status is required")
    if all(status is LegStatus.FILLED for status in leg_statuses):
        return RequestStatus.ALL_FILLED
    if all(status in _FAILURES for status in leg_statuses):
        return RequestStatus.ALL_FAILED
    has_fill = any(status in _FILL_PROGRESS for status in leg_statuses)
    has_failure = any(status in _FAILURES for status in leg_statuses)
    only_fill_or_failure = all(
        status in _FILL_PROGRESS or status in _FAILURES for status in leg_statuses
    )
    if has_fill and has_failure and only_fill_or_failure:
        return RequestStatus.PARTIAL
    return RequestStatus.IN_PROGRESS
