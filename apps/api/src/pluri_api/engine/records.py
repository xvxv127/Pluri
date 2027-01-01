from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from pydantic import field_validator

from pluri_api.domain.enums import RequestType
from pluri_api.domain.models import DomainModel, Text
from pluri_api.engine.enums import LegStatus
from pluri_api.engine.models import Leg, NonNegInt, SequenceNo


def _reject_floats(value: object) -> None:
    if isinstance(value, float):
        raise ValueError("payload must not contain a binary float")
    if isinstance(value, dict):
        for item in value.values():
            _reject_floats(item)
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            _reject_floats(item)


class ActionRecord(DomainModel):
    """Stored identity of one user action. The legs live beside this record."""

    user_id: Text
    request_id: UUID
    kind: RequestType
    request_fingerprint: Text
    created_ms: NonNegInt

    @field_validator("request_id", mode="before")
    @classmethod
    def request_id_is_uuid(cls, value: object) -> object:
        if isinstance(value, UUID):
            return value
        if isinstance(value, str):
            return UUID(value)
        raise ValueError("request_id must be a UUID")


class EventRecord(DomainModel):
    """One committed leg event. Unique per leg and sequence."""

    leg_id: UUID
    sequence: SequenceNo
    event_type: Text
    payload: dict[str, Any]
    recorded_ms: NonNegInt
    resulting_status: LegStatus
    resulting_version: NonNegInt

    @field_validator("leg_id", mode="before")
    @classmethod
    def leg_id_is_uuid(cls, value: object) -> object:
        if isinstance(value, UUID):
            return value
        if isinstance(value, str):
            return UUID(value)
        raise ValueError("leg_id must be a UUID")

    @field_validator("payload")
    @classmethod
    def payload_has_no_floats(cls, value: dict[str, Any]) -> dict[str, Any]:
        _reject_floats(value)
        return value


@dataclass(frozen=True)
class PendingActionRef:
    """One stored OPEN action that still has a PENDING leg. Repr hides ids."""

    user_id: str
    request_id: UUID
    created_ms: int

    def __repr__(self) -> str:
        return "PendingActionRef()"

    def __str__(self) -> str:
        return "PendingActionRef()"


class OpenAttempt(DomainModel):
    """One stuck attempt, with the owner recovery must use."""

    user_id: Text
    request_id: UUID
    leg: Leg

    @field_validator("request_id", mode="before")
    @classmethod
    def request_id_is_uuid(cls, value: object) -> object:
        if isinstance(value, UUID):
            return value
        if isinstance(value, str):
            return UUID(value)
        raise ValueError("request_id must be a UUID")


class TrackedLeg(DomainModel):
    """One resting OPEN or PARTIALLY_FILLED leg, with the owner tracking must use."""

    user_id: Text
    request_id: UUID
    leg: Leg

    @field_validator("request_id", mode="before")
    @classmethod
    def request_id_is_uuid(cls, value: object) -> object:
        if isinstance(value, UUID):
            return value
        if isinstance(value, str):
            return UUID(value)
        raise ValueError("request_id must be a UUID")


class InflightOpenLeg(DomainModel):
    """One OPEN-kind leg that may not yet be visible on the exchange."""

    user_id: Text
    leg: Leg
    spec: Any

    @field_validator("spec")
    @classmethod
    def spec_is_an_order(cls, value: object) -> object:
        from pluri_api.engine.specs import OrderSpec

        if isinstance(value, OrderSpec):
            return value
        return OrderSpec.model_validate(value)
