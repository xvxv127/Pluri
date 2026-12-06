from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from types import MappingProxyType

from pluri_api.domain.errors import TradingError
from pluri_api.domain.money import parse_decimal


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


ALLOWED_TRANSITIONS: Mapping[LegStatus, frozenset[LegStatus]] = MappingProxyType(
    {
        LegStatus.PENDING: frozenset(
            {LegStatus.VALIDATED, LegStatus.CANCELLED, LegStatus.FAILED}
        ),
        LegStatus.VALIDATED: frozenset(
            {LegStatus.SUBMITTING, LegStatus.CANCELLED, LegStatus.FAILED}
        ),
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
)

TERMINAL_STATUSES = frozenset(
    {
        LegStatus.REJECTED,
        LegStatus.FILLED,
        LegStatus.CANCELLED,
        LegStatus.EXPIRED,
        LegStatus.FAILED,
    }
)

_ATTENTION_STATUSES = frozenset(
    {
        LegStatus.REJECTED,
        LegStatus.FAILED,
        LegStatus.CANCELLED,
        LegStatus.EXPIRED,
    }
)


@dataclass(frozen=True, slots=True)
class LegOutcome:
    """One leg after an attempt, including any quantity already filled."""

    status: LegStatus
    filled_quantity: Decimal

    def __post_init__(self) -> None:
        quantity = parse_decimal(self.filled_quantity)
        if quantity < 0:
            raise ValueError("filled_quantity must not be negative")
        if self.status is LegStatus.FILLED and quantity <= 0:
            raise ValueError("FILLED requires filled_quantity greater than zero")
        if quantity == 0:
            quantity = Decimal(0)
        object.__setattr__(self, "filled_quantity", quantity)


@dataclass(frozen=True, slots=True)
class RequestDerivation:
    status: RequestStatus
    is_final: bool


def transition(current: LegStatus, new: LegStatus) -> LegStatus:
    """Move a leg from one status to the next allowed status.

    UNKNOWN may be resolved to FAILED or REJECTED only after the exchange has
    confirmed by order lookup that no such order exists, with a re-check after
    a grace period. An immediate fill response must be recorded by passing
    through ACCEPTED first.
    """
    if new not in ALLOWED_TRANSITIONS[current]:
        raise InvalidTransition(current, new)
    return new


def is_terminal(status: LegStatus) -> bool:
    return status in TERMINAL_STATUSES


def fill_needs_attention(status: LegStatus) -> bool:
    """Whether a fill on this leg must raise an operator alert.

    The engine must always record fills regardless of leg status. A fill that
    arrives for REJECTED, FAILED, CANCELLED, or EXPIRED is still recorded, and
    it must also raise an operator alert.
    """
    return status in _ATTENTION_STATUSES


def derive_request_status(legs: Sequence[LegOutcome]) -> RequestDerivation:
    """Summarise every leg. is_final is true only when every leg is terminal."""
    if len(legs) == 0:
        raise ValueError("at least one leg is required")
    if any(not is_terminal(leg.status) for leg in legs):
        return RequestDerivation(RequestStatus.IN_PROGRESS, False)
    if all(leg.status is LegStatus.FILLED for leg in legs):
        return RequestDerivation(RequestStatus.ALL_FILLED, True)
    if not any(leg.filled_quantity > 0 for leg in legs):
        return RequestDerivation(RequestStatus.ALL_FAILED, True)
    return RequestDerivation(RequestStatus.PARTIAL, True)
