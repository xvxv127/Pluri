import asyncio
import copy
from collections.abc import Mapping
from uuid import UUID

from pluri_api.domain.enums import RequestType
from pluri_api.engine.enums import AttemptState, LegStatus
from pluri_api.engine.freshness import is_fresh_leg
from pluri_api.engine.machine import apply
from pluri_api.engine.models import Action, EngineEvent, Leg
from pluri_api.engine.records import (
    ActionRecord,
    EventRecord,
    InflightOpenLeg,
    OpenAttempt,
    PendingActionRef,
    TrackedLeg,
)
from pluri_api.engine.repository import (
    EventConflict,
    InjectedTestFailure,
    InvalidNewAction,
    LegIdConflict,
    NotFound,
    RequestIdConflict,
)
from pluri_api.engine.serialization import (
    event_from_payload,
    event_to_payload,
    payloads_equal,
)
from pluri_api.engine.specs import LegSpec, OrderSpec, require_kind_specs

_OPEN_ATTEMPTS = frozenset({AttemptState.SENDING, AttemptState.UNCLEAR})
_TRACKED_STATUSES = frozenset({LegStatus.OPEN, LegStatus.PARTIALLY_FILLED})
_INFLIGHT_OPEN_STATUSES = frozenset(
    {LegStatus.SENDING, LegStatus.UNCLEAR, LegStatus.NEEDS_REVIEW}
)


class InMemoryEngineRepository:
    """In-process engine store. Test double for the later Postgres repository.

    SIMULATED storage: nothing here is a database. Snapshot and restore exist
    only so tests can prove a restart sees the last committed state.
    """

    def __init__(self) -> None:
        self._actions: dict[tuple[str, UUID], ActionRecord] = {}
        self._action_legs: dict[tuple[str, UUID], tuple[UUID, ...]] = {}
        self._legs: dict[UUID, Leg] = {}
        self._leg_owners: dict[UUID, str] = {}
        self._initial_legs: dict[UUID, Leg] = {}
        self._events: dict[UUID, list[EventRecord]] = {}
        self._specs: dict[UUID, LegSpec] = {}
        self._leg_locks: dict[UUID, asyncio.Lock] = {}
        self._create_lock = asyncio.Lock()
        self._fail_create_on_leg_index: int | None = None
        self._fail_create_after_specs = False
        self._fail_apply_between_writes = False

    def arm_create_failure_on_leg(self, index: int) -> None:
        """Test only. Fail while storing this leg index, then store nothing."""
        self._fail_create_on_leg_index = index

    def arm_apply_failure_between_writes(self) -> None:
        """Test only. Fail after the new leg is computed and before either write."""
        self._fail_apply_between_writes = True

    def arm_create_failure_after_specs(self) -> None:
        """Test only. Fail after specs are written, then store nothing."""
        self._fail_create_after_specs = True

    def snapshot(self) -> dict[str, object]:
        """Test only. Deep copy of committed state."""
        return {
            "actions": copy.deepcopy(self._actions),
            "action_legs": copy.deepcopy(self._action_legs),
            "legs": copy.deepcopy(self._legs),
            "leg_owners": copy.deepcopy(self._leg_owners),
            "initial_legs": copy.deepcopy(self._initial_legs),
            "events": copy.deepcopy(self._events),
            "specs": copy.deepcopy(self._specs),
        }

    def restore(self, snapshot: dict[str, object]) -> None:
        """Test only. Replace live state with a snapshot, as after a restart."""
        self._actions = copy.deepcopy(snapshot["actions"])  # type: ignore[assignment]
        self._action_legs = copy.deepcopy(snapshot["action_legs"])  # type: ignore[assignment]
        self._legs = copy.deepcopy(snapshot["legs"])  # type: ignore[assignment]
        self._leg_owners = copy.deepcopy(snapshot["leg_owners"])  # type: ignore[assignment]
        self._initial_legs = copy.deepcopy(snapshot["initial_legs"])  # type: ignore[assignment]
        self._events = copy.deepcopy(snapshot["events"])  # type: ignore[assignment]
        self._specs = copy.deepcopy(snapshot["specs"])  # type: ignore[assignment]
        self._leg_locks = {}
        self._fail_create_on_leg_index = None
        self._fail_create_after_specs = False
        self._fail_apply_between_writes = False

    def initial_leg(self, leg_id: UUID) -> Leg:
        """Test only. The leg as stored at create_action, before any event."""
        leg = self._initial_legs.get(leg_id)
        if leg is None:
            raise NotFound("leg was not found")
        return _copy_leg(leg)

    async def create_action(
        self,
        user_id: str,
        action: Action,
        kind: RequestType,
        request_fingerprint: str,
        now_ms: int,
        specs: Mapping[UUID, LegSpec],
    ) -> tuple[ActionRecord, Action, bool]:
        async with self._create_lock:
            for leg in action.legs:
                if not is_fresh_leg(leg):
                    raise InvalidNewAction("create_action requires a fresh PENDING leg")
            try:
                require_kind_specs(kind, action.legs, specs)
            except ValueError:
                raise InvalidNewAction(
                    "create_action requires a matching spec for every leg"
                ) from None
            key = (user_id, action.request_id)
            existing = self._actions.get(key)
            if existing is not None:
                if existing.request_fingerprint != request_fingerprint:
                    raise RequestIdConflict("request_id was reused with a different fingerprint")
                return _copy_record(existing), self._action_from_store(key), False
            for leg in action.legs:
                if leg.leg_id in self._legs:
                    raise LegIdConflict("leg_id is already stored")
            record = ActionRecord(
                user_id=user_id,
                request_id=action.request_id,
                kind=kind,
                request_fingerprint=request_fingerprint,
                created_ms=now_ms,
            )
            pending_legs: dict[UUID, Leg] = {}
            pending_events: dict[UUID, list[EventRecord]] = {}
            pending_specs: dict[UUID, LegSpec] = {}
            for index, leg in enumerate(action.legs):
                if self._fail_create_on_leg_index == index:
                    self._fail_create_on_leg_index = None
                    raise InjectedTestFailure("injected create failure")
                pending_legs[leg.leg_id] = _copy_leg(leg)
                pending_events[leg.leg_id] = []
                pending_specs[leg.leg_id] = _copy_spec(specs[leg.leg_id])
            if self._fail_create_after_specs:
                self._fail_create_after_specs = False
                raise InjectedTestFailure("injected create failure")
            self._actions[key] = record
            self._action_legs[key] = tuple(leg.leg_id for leg in action.legs)
            for leg_id, stored in pending_legs.items():
                self._legs[leg_id] = stored
                self._leg_owners[leg_id] = user_id
                self._initial_legs[leg_id] = _copy_leg(stored)
                self._events[leg_id] = pending_events[leg_id]
                self._specs[leg_id] = pending_specs[leg_id]
            return _copy_record(record), self._action_from_store(key), True

    async def get_action(self, user_id: str, request_id: UUID) -> tuple[ActionRecord, Action]:
        key = (user_id, request_id)
        record = self._actions.get(key)
        if record is None:
            raise NotFound("action was not found")
        return _copy_record(record), self._action_from_store(key)

    async def get_leg(self, user_id: str, leg_id: UUID) -> Leg:
        return _copy_leg(self._owned_leg(user_id, leg_id))

    async def list_events(self, user_id: str, leg_id: UUID) -> list[EventRecord]:
        self._owned_leg(user_id, leg_id)
        return [_copy_event(item) for item in self._events[leg_id]]

    async def apply_event(self, leg_id: UUID, event: EngineEvent, now_ms: int) -> Leg:
        """System-level, engine internal. Never call with an id that came from a
        client without first reading the leg through get_leg(user_id, leg_id).
        """
        lock = self._leg_locks.setdefault(leg_id, asyncio.Lock())
        async with lock:
            current = self._legs.get(leg_id)
            if current is None:
                raise NotFound("leg was not found")
            payload = event_to_payload(event)
            if current.last_sequence > 0 and event.sequence == current.last_sequence:
                stored = self._event_at(leg_id, event.sequence)
                if stored is None:
                    raise EventConflict("stored sequence has no event row")
                if payloads_equal(stored.payload, payload):
                    return _copy_leg(current)
                raise EventConflict("sequence was reused with a different payload")
            updated = apply(current, event)
            if _unchanged(current, updated):
                return _copy_leg(current)
            record = EventRecord(
                leg_id=leg_id,
                sequence=event.sequence,
                event_type=type(event).__name__,
                payload=payload,
                recorded_ms=now_ms,
                resulting_status=updated.status,
                resulting_version=updated.version,
            )
            if self._fail_apply_between_writes:
                self._fail_apply_between_writes = False
                raise InjectedTestFailure("injected apply failure")
            self._legs[leg_id] = _copy_leg(updated)
            self._events[leg_id] = [*self._events[leg_id], record]
            return _copy_leg(updated)

    async def get_order_spec(self, user_id: str, leg_id: UUID) -> OrderSpec:
        spec = await self.get_leg_spec(user_id, leg_id)
        if not isinstance(spec, OrderSpec):
            raise NotFound("leg was not found")
        return spec

    async def get_order_specs(
        self, user_id: str, request_id: UUID
    ) -> dict[UUID, OrderSpec]:
        found = await self.get_leg_specs(user_id, request_id)
        orders: dict[UUID, OrderSpec] = {}
        for leg_id, spec in found.items():
            if not isinstance(spec, OrderSpec):
                raise NotFound("leg was not found")
            orders[leg_id] = spec
        return orders

    async def get_leg_spec(self, user_id: str, leg_id: UUID) -> LegSpec:
        self._owned_leg(user_id, leg_id)
        spec = self._specs.get(leg_id)
        if spec is None:
            raise NotFound("leg was not found")
        return _copy_spec(spec)

    async def get_leg_specs(
        self, user_id: str, request_id: UUID
    ) -> dict[UUID, LegSpec]:
        key = (user_id, request_id)
        if key not in self._actions:
            raise NotFound("action was not found")
        return {
            leg_id: _copy_spec(self._specs[leg_id]) for leg_id in self._action_legs[key]
        }

    async def list_pending_open_actions(self, limit: int) -> list[PendingActionRef]:
        _check_pending_limit(limit)
        found: list[PendingActionRef] = []
        for key, record in self._actions.items():
            if record.kind is not RequestType.OPEN:
                continue
            legs = self._action_legs[key]
            if not any(self._legs[leg_id].status is LegStatus.PENDING for leg_id in legs):
                continue
            found.append(
                PendingActionRef(
                    user_id=record.user_id,
                    request_id=record.request_id,
                    created_ms=record.created_ms,
                )
            )
        found.sort(key=lambda item: (item.created_ms, item.request_id))
        return found[:limit]

    async def list_open_attempts_for_recovery(self) -> list[OpenAttempt]:
        found: list[OpenAttempt] = []
        for leg_id, leg in self._legs.items():
            if leg.attempts and leg.attempts[-1].state in _OPEN_ATTEMPTS:
                found.append(
                    OpenAttempt(
                        user_id=self._leg_owners[leg_id],
                        request_id=leg.request_id,
                        leg=_copy_leg(leg),
                    )
                )
        return found

    async def list_open_legs_for_tracking(self) -> list[TrackedLeg]:
        found: list[TrackedLeg] = []
        for leg_id, leg in self._legs.items():
            if (
                leg.status in _TRACKED_STATUSES
                and leg.attempts
                and leg.attempts[-1].state is AttemptState.PLACED
            ):
                found.append(
                    TrackedLeg(
                        user_id=self._leg_owners[leg_id],
                        request_id=leg.request_id,
                        leg=_copy_leg(leg),
                    )
                )
        found.sort(key=lambda item: item.leg.leg_id)
        return found

    async def list_inflight_open_legs(
        self, exchange_code: str, account_ref: str
    ) -> list[InflightOpenLeg]:
        found: list[InflightOpenLeg] = []
        for leg_id, leg in self._legs.items():
            if leg.status not in _INFLIGHT_OPEN_STATUSES:
                continue
            if leg.exchange_code != exchange_code or leg.account_ref != account_ref:
                continue
            user_id = self._leg_owners[leg_id]
            record = self._actions.get((user_id, leg.request_id))
            if record is None or record.kind is not RequestType.OPEN:
                continue
            spec = self._specs.get(leg_id)
            if not isinstance(spec, OrderSpec):
                continue
            found.append(
                InflightOpenLeg(
                    user_id=user_id,
                    leg=_copy_leg(leg),
                    spec=_copy_spec(spec),  # type: ignore[arg-type]
                )
            )
        found.sort(key=lambda item: item.leg.leg_id)
        return found

    def _owned_leg(self, user_id: str, leg_id: UUID) -> Leg:
        leg = self._legs.get(leg_id)
        if leg is None or self._leg_owners.get(leg_id) != user_id:
            raise NotFound("leg was not found")
        return leg

    def _action_from_store(self, key: tuple[str, UUID]) -> Action:
        record = self._actions[key]
        legs = tuple(_copy_leg(self._legs[leg_id]) for leg_id in self._action_legs[key])
        return Action(request_id=record.request_id, legs=legs)

    def _event_at(self, leg_id: UUID, sequence: int) -> EventRecord | None:
        for item in self._events[leg_id]:
            if item.sequence == sequence:
                return item
        return None


_PENDING_LIST_MAX = 200
_PENDING_LIMIT_INVALID = "limit is invalid"


def _check_pending_limit(limit: int) -> None:
    if (
        isinstance(limit, bool)
        or not isinstance(limit, int)
        or limit < 1
        or limit > _PENDING_LIST_MAX
    ):
        raise ValueError(_PENDING_LIMIT_INVALID)


def _copy_leg(leg: Leg) -> Leg:
    return Leg.model_validate(leg.model_dump())


def _copy_spec(spec: LegSpec) -> LegSpec:
    return type(spec).model_validate(spec.model_dump())


def _copy_record(record: ActionRecord) -> ActionRecord:
    return ActionRecord.model_validate(record.model_dump())


def _copy_event(record: EventRecord) -> EventRecord:
    copied = EventRecord.model_validate(record.model_dump())
    event_from_payload(copied.payload)
    return copied


def _unchanged(before: Leg, after: Leg) -> bool:
    return (
        after.version == before.version
        and after.last_sequence == before.last_sequence
        and after.status is before.status
    )
