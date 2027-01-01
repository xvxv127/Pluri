from collections.abc import Mapping
from typing import Protocol
from uuid import UUID

from pluri_api.domain.enums import RequestType
from pluri_api.domain.errors import TradingError
from pluri_api.engine.models import Action, EngineEvent, Leg
from pluri_api.engine.records import (
    ActionRecord,
    EventRecord,
    InflightOpenLeg,
    OpenAttempt,
    PendingActionRef,
    TrackedLeg,
)
from pluri_api.engine.specs import LegSpec, OrderSpec


class RequestIdConflict(TradingError):
    """The same user reused a request_id with a different fingerprint."""

    code = "request_id_conflict"


class EventConflict(TradingError):
    """The same leg sequence was reused with a different event payload."""

    code = "event_conflict"


class NotFound(TradingError):
    """The action or leg is missing, or it belongs to another user."""

    code = "not_found"


class InvalidNewAction(TradingError):
    """create_action was given a non-fresh leg or a spec that does not match."""

    code = "invalid_new_action"


class LegIdConflict(TradingError):
    """A new action reused a leg_id that is already stored."""

    code = "leg_id_conflict"


class StorageBusy(TradingError):
    """retryable: database busy or unreachable. If it was raised while a commit
    was in flight, the outcome of that commit is UNKNOWN; retrying the SAME
    event is always safe because an identical duplicate of the last sequence
    is a no-op that returns the stored leg.
    """

    code = "storage_busy"


class StorageIntegrityError(TradingError):
    """The store rejected a write or could not rebuild a stored row."""

    code = "storage_integrity_error"


class InjectedTestFailure(Exception):
    """TEST ONLY. Raised by repository test hooks. Never used in production."""


class EngineRepository(Protocol):
    """Storage boundary for engine actions, legs and events.

    Every call takes now_ms from the caller. The repository never reads a clock
    and never edits a leg except by calling the machine.
    """

    async def create_action(
        self,
        user_id: str,
        action: Action,
        kind: RequestType,
        request_fingerprint: str,
        now_ms: int,
        specs: Mapping[UUID, LegSpec],
    ) -> tuple[ActionRecord, Action, bool]:
        """Store the action, every leg and every spec, or store nothing.

        Every leg must be fresh: PENDING, no attempts, filled_quantity 0,
        version 0, last_sequence 0. specs must contain exactly one spec
        per leg of this call's action, the spec type must match the action
        kind, and each spec must agree with its leg on quantity and
        exchange_code. Otherwise InvalidNewAction, and nothing is stored.
        A reused leg_id raises LegIdConflict.
        The same user, request_id and fingerprint returns the existing action
        with created=False and ignores the new spec contents. A different
        fingerprint raises RequestIdConflict.
        """

    async def get_action(self, user_id: str, request_id: UUID) -> tuple[ActionRecord, Action]:
        """Return the action for this user. Another user's request_id is NotFound."""

    async def get_leg(self, user_id: str, leg_id: UUID) -> Leg:
        """Return the stored leg for this user.

        Another user's leg, or a missing leg, is NotFound. The same error is
        used for both, so existence is not revealed.
        """

    async def list_events(self, user_id: str, leg_id: UUID) -> list[EventRecord]:
        """Return committed events for this user's leg, ordered by sequence.

        Another user's leg, or a missing leg, is NotFound.
        """

    async def apply_event(self, leg_id: UUID, event: EngineEvent, now_ms: int) -> Leg:
        """Apply one event through the machine and commit the leg and event together.

        System-level, engine internal. Never call with an id that came from a
        client without first reading the leg through get_leg(user_id, leg_id).
        Returns only after the commit. An early LookupNotFound or
        OperationNotApplied stores no event.
        """

    async def get_order_spec(self, user_id: str, leg_id: UUID) -> OrderSpec:
        """Return the stored order spec for this user's leg.

        Another user's leg, or a missing leg, is NotFound. A stored spec that
        is not an OrderSpec is also NotFound, so a cancel or leverage spec is
        never returned as an order spec.
        """

    async def get_order_specs(
        self, user_id: str, request_id: UUID
    ) -> dict[UUID, OrderSpec]:
        """Return every stored order spec for this user's action, keyed by leg_id.

        Another user's request_id, or a missing action, is NotFound. If any
        stored spec is not an OrderSpec, the call raises NotFound.
        """

    async def get_leg_spec(self, user_id: str, leg_id: UUID) -> LegSpec:
        """Return the stored spec of any kind for this user's leg.

        Another user's leg, or a missing leg, is NotFound.
        """

    async def get_leg_specs(
        self, user_id: str, request_id: UUID
    ) -> dict[UUID, LegSpec]:
        """Return every stored spec for this user's action, keyed by leg_id.

        Another user's request_id, or a missing action, is NotFound.
        """

    async def list_pending_open_actions(self, limit: int) -> list[PendingActionRef]:
        """OPEN actions that still have at least one PENDING leg, oldest first.

        System-level, all users. limit must be between 1 and 200. An index for
        this read will be added later by a reviewed migration.
        """

    async def list_open_attempts_for_recovery(self) -> list[OpenAttempt]:
        """Recovery only. Stuck SENDING or UNCLEAR attempts, all users, with owner."""

    async def list_open_legs_for_tracking(self) -> list[TrackedLeg]:
        """Tracking only. OPEN or PARTIALLY_FILLED legs whose last attempt is PLACED.

        System-level, all users, with owner. Ordered by leg_id.
        """

    async def list_inflight_open_legs(
        self, exchange_code: str, account_ref: str
    ) -> list[InflightOpenLeg]:
        """OPEN-kind SENDING, UNCLEAR or NEEDS_REVIEW legs for one account.

        System-level, all users. A stored spec that is not an OrderSpec is skipped.
        """
