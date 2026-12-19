from typing import Annotated
from uuid import UUID

from pydantic import BeforeValidator, field_validator, model_validator

from pluri_api.domain.enums import OrderStatus
from pluri_api.domain.ids import derive_client_order_id
from pluri_api.domain.models import DomainModel, ShortId, Text
from pluri_api.domain.money import NonNegativeDecimal, PositiveDecimal
from pluri_api.engine.enums import ActorKind, AttemptState, LegStatus, ManualResolution

LIVE_ATTEMPT_STATES = frozenset({AttemptState.SENDING, AttemptState.UNCLEAR})
PLACED_ORDER_STATUSES = frozenset(
    {
        OrderStatus.OPEN,
        OrderStatus.PARTIALLY_FILLED,
        OrderStatus.FILLED,
        OrderStatus.CANCELLED,
    }
)
FILL_ORDER_STATUSES = frozenset(
    {OrderStatus.OPEN, OrderStatus.PARTIALLY_FILLED, OrderStatus.FILLED}
)


def _plain_int(value: object) -> object:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("a whole number is required")
    return value


def _non_negative_int(value: object) -> object:
    number = _plain_int(value)
    if not isinstance(number, int) or number < 0:
        raise ValueError("a non-negative whole number is required")
    return number


def _positive_int(value: object) -> object:
    number = _plain_int(value)
    if not isinstance(number, int) or number < 1:
        raise ValueError("a whole number of at least 1 is required")
    return number


NonNegInt = Annotated[int, BeforeValidator(_non_negative_int)]
PositiveAttempt = Annotated[int, BeforeValidator(_positive_int)]
SequenceNo = Annotated[int, BeforeValidator(_positive_int)]


def fill_matches_status(
    status: OrderStatus, filled: object, quantity: object
) -> bool:
    """Whether a reported order status agrees with the filled quantity."""
    if status is OrderStatus.OPEN:
        return filled == 0
    if status is OrderStatus.PARTIALLY_FILLED:
        return filled > 0 and filled < quantity
    if status is OrderStatus.FILLED:
        return filled == quantity
    if status is OrderStatus.CANCELLED:
        return filled <= quantity
    return False


class Attempt(DomainModel):
    """One placement attempt. The client order id is never reused."""

    attempt_no: PositiveAttempt
    client_order_id: ShortId
    state: AttemptState
    not_before_lookup_ms: NonNegInt
    conclusive_after_ms: NonNegInt | None = None
    exchange_order_id: Text | None = None
    reason: Text | None = None

    @model_validator(mode="after")
    def conclusive_time_only_when_unclear(self) -> "Attempt":
        if self.state is AttemptState.UNCLEAR and self.conclusive_after_ms is None:
            raise ValueError("UNCLEAR requires conclusive_after_ms")
        if self.state is not AttemptState.UNCLEAR and self.conclusive_after_ms is not None:
            raise ValueError("conclusive_after_ms may be set only when state is UNCLEAR")
        return self


class Leg(DomainModel):
    """One account's slice of an action. request_id is required to check client ids."""

    request_id: UUID
    leg_id: UUID
    account_ref: Text
    exchange_code: Text
    quantity: PositiveDecimal
    status: LegStatus
    filled_quantity: NonNegativeDecimal
    attempts: tuple[Attempt, ...] = ()
    version: NonNegInt = 0
    last_sequence: NonNegInt = 0

    @field_validator("request_id", "leg_id", mode="before")
    @classmethod
    def ids_are_uuids(cls, value: object) -> object:
        if isinstance(value, UUID):
            return value
        if isinstance(value, str):
            return UUID(value)
        raise ValueError("request_id and leg_id must be UUIDs")

    @model_validator(mode="after")
    def leg_invariants(self) -> "Leg":
        if self.filled_quantity > self.quantity:
            raise ValueError("filled_quantity cannot exceed quantity")
        if self.status is LegStatus.FILLED and self.filled_quantity != self.quantity:
            raise ValueError("FILLED requires filled_quantity equal to quantity")
        if self.status is LegStatus.DONE and self.filled_quantity != 0:
            raise ValueError("DONE requires filled_quantity of zero")
        if self.status is LegStatus.DONE and (
            not self.attempts or self.attempts[-1].state is not AttemptState.PLACED
        ):
            raise ValueError("DONE requires the last attempt to be PLACED")
        if self.status is LegStatus.OPEN and self.filled_quantity != 0:
            raise ValueError("OPEN requires filled_quantity of zero")
        if self.status is LegStatus.PARTIALLY_FILLED and not (
            0 < self.filled_quantity < self.quantity
        ):
            raise ValueError("PARTIALLY_FILLED requires a fill between zero and quantity")
        numbers = [attempt.attempt_no for attempt in self.attempts]
        if numbers != list(range(1, len(numbers) + 1)):
            raise ValueError("attempt numbers must be 1..n consecutive")
        live = [
            attempt
            for attempt in self.attempts
            if attempt.state in LIVE_ATTEMPT_STATES
        ]
        if len(live) > 1:
            raise ValueError("at most one attempt may be SENDING or UNCLEAR")
        if live and live[0] is not self.attempts[-1]:
            raise ValueError("a live attempt must be the last attempt")
        for attempt in self.attempts:
            expected = derive_client_order_id(
                self.request_id, self.leg_id, attempt.attempt_no
            )
            if attempt.client_order_id != expected:
                raise ValueError("client_order_id must equal derive_client_order_id")
        if self.status is LegStatus.PENDING and live:
            raise ValueError("PENDING cannot have a live attempt")
        if self.status is LegStatus.SENDING and (
            not self.attempts or self.attempts[-1].state is not AttemptState.SENDING
        ):
            raise ValueError("SENDING requires the last attempt to be SENDING")
        if self.status is LegStatus.UNCLEAR and (
            not self.attempts or self.attempts[-1].state is not AttemptState.UNCLEAR
        ):
            raise ValueError("UNCLEAR requires the last attempt to be UNCLEAR")
        return self


class Action(DomainModel):
    """One user request and its legs. ActionStatus is derived, never stored here."""

    request_id: UUID
    legs: tuple[Leg, ...]

    @field_validator("request_id", mode="before")
    @classmethod
    def request_id_is_uuid(cls, value: object) -> object:
        if isinstance(value, UUID):
            return value
        if isinstance(value, str):
            return UUID(value)
        raise ValueError("request_id must be a UUID")

    @model_validator(mode="after")
    def legs_belong_to_this_request(self) -> "Action":
        if len(self.legs) == 0:
            raise ValueError("at least one leg is required")
        seen: set[UUID] = set()
        for leg in self.legs:
            if leg.request_id != self.request_id:
                raise ValueError("every leg must carry this action's request_id")
            if leg.leg_id in seen:
                raise ValueError("leg_id values must be unique")
            seen.add(leg.leg_id)
        return self


class _AttemptEvent(DomainModel):
    sequence: SequenceNo
    attempt_no: PositiveAttempt


class PreflightFailed(DomainModel):
    sequence: SequenceNo
    reason: Text


class AttemptStarted(_AttemptEvent):
    not_before_lookup_ms: NonNegInt
    claim_id: ShortId


class AdapterPlaced(_AttemptEvent):
    order_status: OrderStatus
    filled_quantity: NonNegativeDecimal
    exchange_order_id: Text

    @field_validator("order_status")
    @classmethod
    def status_is_a_placed_order(cls, value: OrderStatus) -> OrderStatus:
        if value not in PLACED_ORDER_STATUSES:
            raise ValueError("order_status must be OPEN, PARTIALLY_FILLED, FILLED or CANCELLED")
        return value


class AdapterRejected(_AttemptEvent):
    reason: Text


class AdapterNotSent(_AttemptEvent):
    reason: Text


class AdapterUnclear(_AttemptEvent):
    conclusive_after_ms: NonNegInt


class LookupFound(_AttemptEvent):
    order_status: OrderStatus
    filled_quantity: NonNegativeDecimal
    exchange_order_id: Text

    @field_validator("order_status")
    @classmethod
    def status_is_a_placed_order(cls, value: OrderStatus) -> OrderStatus:
        if value not in PLACED_ORDER_STATUSES:
            raise ValueError("order_status must be OPEN, PARTIALLY_FILLED, FILLED or CANCELLED")
        return value


class LookupNotFound(_AttemptEvent):
    now_ms: NonNegInt


class LookupRejected(_AttemptEvent):
    reason: Text


class FillUpdate(_AttemptEvent):
    order_status: OrderStatus
    filled_quantity: NonNegativeDecimal
    exchange_order_id: Text

    @field_validator("order_status")
    @classmethod
    def status_is_a_fill_status(cls, value: OrderStatus) -> OrderStatus:
        if value not in FILL_ORDER_STATUSES:
            raise ValueError("order_status must be OPEN, PARTIALLY_FILLED or FILLED")
        return value


class CancelConfirmed(_AttemptEvent):
    pass


class ResendRequested(_AttemptEvent):
    now_ms: NonNegInt


class OperationDone(_AttemptEvent):
    """Confirm a cancel, cancel-all or leverage operation. No fill is recorded.

    The machine does not know the action kind. Services that emit this event
    must use it only for CANCEL, CANCEL_ALL and SET_LEVERAGE. Order-specific
    services stay behind the OPEN-only guard.
    """


class OperationNotApplied(_AttemptEvent):
    """The unclear operation was not applied. The leg may be sent again.

    The machine does not know the action kind. Services that emit this event
    must use it only for CANCEL, CANCEL_ALL and SET_LEVERAGE. now_ms follows
    the same early-lookup rule as LookupNotFound.
    """

    now_ms: NonNegInt


class ManualResolved(DomainModel):
    """Human override for a NEEDS_REVIEW or UNCLEAR leg.

    The operator's filled_quantity replaces the recorded one, even if lower.
    The human report is the truth, and the previous value stays in the event log.
    """

    sequence: SequenceNo
    resolution: ManualResolution
    filled_quantity: NonNegativeDecimal
    exchange_order_id: Text | None = None
    note: Text
    actor: ShortId
    actor_kind: ActorKind


EngineEvent = (
    PreflightFailed
    | AttemptStarted
    | AdapterPlaced
    | AdapterRejected
    | AdapterNotSent
    | AdapterUnclear
    | LookupFound
    | LookupNotFound
    | LookupRejected
    | FillUpdate
    | CancelConfirmed
    | ResendRequested
    | OperationDone
    | OperationNotApplied
    | ManualResolved
)
