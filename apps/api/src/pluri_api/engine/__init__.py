"""Pure execution-engine state. No clocks, no I/O, no adapter calls."""

from pluri_api.engine.enums import ActionStatus, AttemptState, LegStatus
from pluri_api.engine.machine import (
    IllegalTransition,
    apply,
    can_resend,
    can_send,
    derive_action_status,
    fold,
)
from pluri_api.engine.models import (
    Action,
    AdapterNotSent,
    AdapterPlaced,
    AdapterRejected,
    AdapterUnclear,
    Attempt,
    AttemptStarted,
    CancelConfirmed,
    FillUpdate,
    Leg,
    LookupFound,
    LookupNotFound,
    PreflightFailed,
    ResendRequested,
)

__all__ = [
    "Action",
    "ActionStatus",
    "AdapterNotSent",
    "AdapterPlaced",
    "AdapterRejected",
    "AdapterUnclear",
    "Attempt",
    "AttemptStarted",
    "AttemptState",
    "CancelConfirmed",
    "FillUpdate",
    "IllegalTransition",
    "Leg",
    "LegStatus",
    "LookupFound",
    "LookupNotFound",
    "PreflightFailed",
    "ResendRequested",
    "apply",
    "can_resend",
    "can_send",
    "derive_action_status",
    "fold",
]
