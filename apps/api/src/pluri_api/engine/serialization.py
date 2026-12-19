from typing import Any

from pluri_api.engine.models import (
    AdapterNotSent,
    AdapterPlaced,
    AdapterRejected,
    AdapterUnclear,
    AttemptStarted,
    CancelConfirmed,
    EngineEvent,
    FillUpdate,
    Leg,
    LookupFound,
    LookupNotFound,
    LookupRejected,
    ManualResolved,
    OperationDone,
    OperationNotApplied,
    PreflightFailed,
    ResendRequested,
)
from pluri_api.engine.records import _reject_floats

_EVENT_TYPES: dict[str, type] = {
    "PreflightFailed": PreflightFailed,
    "AttemptStarted": AttemptStarted,
    "AdapterPlaced": AdapterPlaced,
    "AdapterRejected": AdapterRejected,
    "AdapterNotSent": AdapterNotSent,
    "AdapterUnclear": AdapterUnclear,
    "LookupFound": LookupFound,
    "LookupNotFound": LookupNotFound,
    "LookupRejected": LookupRejected,
    "FillUpdate": FillUpdate,
    "CancelConfirmed": CancelConfirmed,
    "ResendRequested": ResendRequested,
    "OperationDone": OperationDone,
    "OperationNotApplied": OperationNotApplied,
    "ManualResolved": ManualResolved,
}


def event_to_payload(event: EngineEvent) -> dict[str, Any]:
    """JSON-safe event body. Decimals are strings. The type name is included."""
    payload = event.model_dump(mode="json")
    payload["type"] = type(event).__name__
    _reject_floats(payload)
    return payload


def event_from_payload(payload: dict[str, Any]) -> EngineEvent:
    """Rebuild an event. An unknown type raises ValueError."""
    if not isinstance(payload, dict):
        raise ValueError("event payload must be a dict")
    _reject_floats(payload)
    kind = payload.get("type")
    if not isinstance(kind, str) or kind not in _EVENT_TYPES:
        raise ValueError("unknown event type")
    body = {key: value for key, value in payload.items() if key != "type"}
    event = _EVENT_TYPES[kind].model_validate(body)
    if not isinstance(event, EngineEvent):
        raise ValueError("unknown event type")
    return event


def leg_to_payload(leg: Leg) -> dict[str, Any]:
    """JSON-safe leg body. Decimals are strings."""
    payload = leg.model_dump(mode="json")
    _reject_floats(payload)
    return payload


def leg_from_payload(payload: dict[str, Any]) -> Leg:
    """Rebuild a leg, including its attempts."""
    if not isinstance(payload, dict):
        raise ValueError("leg payload must be a dict")
    _reject_floats(payload)
    return Leg.model_validate(payload)


def payloads_equal(left: dict[str, Any], right: dict[str, Any]) -> bool:
    return left == right
