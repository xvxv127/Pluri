from enum import StrEnum


class LegStatus(StrEnum):
    """Stored status of one execution leg. ActionStatus is derived from these."""

    PENDING = "PENDING"
    SKIPPED_INVALID = "SKIPPED_INVALID"
    SENDING = "SENDING"
    OPEN = "OPEN"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    REJECTED = "REJECTED"
    UNCLEAR = "UNCLEAR"
    NOT_PLACED = "NOT_PLACED"
    CANCELLED = "CANCELLED"
    FAILED_NOT_SENT = "FAILED_NOT_SENT"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    DONE = "DONE"


class AttemptState(StrEnum):
    """Stored state of one placement attempt. An id is never reused."""

    SENDING = "SENDING"
    PLACED = "PLACED"
    REJECTED = "REJECTED"
    UNCLEAR = "UNCLEAR"
    NOT_PLACED = "NOT_PLACED"
    NOT_SENT = "NOT_SENT"


class ManualResolution(StrEnum):
    """Human decision that can close a NEEDS_REVIEW or UNCLEAR leg."""

    FILLED = "FILLED"
    CANCELLED = "CANCELLED"
    NOT_PLACED = "NOT_PLACED"
    OPERATION_DONE = "OPERATION_DONE"


class ActorKind(StrEnum):
    """Who recorded a manual resolution. Authorization is not decided here."""

    OPERATOR = "OPERATOR"
    USER = "USER"


class ActionStatus(StrEnum):
    """Derived from the legs. Never stored as the source of truth."""

    PENDING = "PENDING"
    IN_PROGRESS = "IN_PROGRESS"
    COMPLETED = "COMPLETED"
    COMPLETED_WITH_FAILURES = "COMPLETED_WITH_FAILURES"
    FAILED = "FAILED"
    NEEDS_ATTENTION = "NEEDS_ATTENTION"
