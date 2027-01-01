from collections.abc import Callable, Mapping
from contextlib import AbstractAsyncContextManager
from typing import Any
from uuid import UUID

import psycopg
from psycopg import AsyncConnection
from psycopg.errors import (
    DeadlockDetected,
    LockNotAvailable,
    QueryCanceled,
    SerializationFailure,
    UniqueViolation,
)
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from pluri_api.domain.enums import RequestType
from pluri_api.domain.errors import TradingError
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
    StorageBusy,
    StorageIntegrityError,
)
from pluri_api.engine.serialization import (
    event_from_payload,
    event_to_payload,
    leg_from_payload,
    leg_to_payload,
    payloads_equal,
)
from pluri_api.engine.specs import (
    LegSpec,
    OrderSpec,
    leg_spec_from_payload,
    require_kind_specs,
    spec_to_payload,
)

ConnectFactory = Callable[[], AbstractAsyncContextManager[AsyncConnection]]

_BUSY_MESSAGE = "storage is busy"
_INTEGRITY_MESSAGE = "storage integrity check failed"


class PostgresEngineRepository:
    """Postgres engine store. Each call uses one explicit transaction."""

    def __init__(
        self,
        connect: ConnectFactory,
        *,
        lock_timeout_s: int = 5,
        statement_timeout_s: int = 15,
    ) -> None:
        self._connect = connect
        self._lock_timeout_s = lock_timeout_s
        self._statement_timeout_s = statement_timeout_s
        self._fail_create_on_leg_index: int | None = None
        self._fail_create_after_specs = False
        self._fail_apply_between_writes = False

    def arm_create_failure_on_leg(self, index: int) -> None:
        """TEST ONLY. Fail after inserting this leg index, then roll back."""
        self._fail_create_on_leg_index = index

    def arm_apply_failure_between_writes(self) -> None:
        """TEST ONLY. Fail after the leg UPDATE and before the event INSERT."""
        self._fail_apply_between_writes = True

    def arm_create_failure_after_specs(self) -> None:
        """TEST ONLY. Fail after specs are inserted, then roll back."""
        self._fail_create_after_specs = True

    async def create_action(
        self,
        user_id: str,
        action: Action,
        kind: RequestType,
        request_fingerprint: str,
        now_ms: int,
        specs: Mapping[UUID, LegSpec],
    ) -> tuple[ActionRecord, Action, bool]:
        for leg in action.legs:
            if not is_fresh_leg(leg):
                raise InvalidNewAction("create_action requires a fresh PENDING leg")
        try:
            require_kind_specs(kind, action.legs, specs)
        except ValueError:
            raise InvalidNewAction(
                "create_action requires a matching spec for every leg"
            ) from None

        async def _create(conn: AsyncConnection) -> tuple[ActionRecord, Action, bool]:
            inserted = await conn.execute(
                """
                INSERT INTO engine_actions (
                    user_id, request_id, kind, request_fingerprint, created_ms
                ) VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (user_id, request_id) DO NOTHING
                RETURNING user_id, request_id, kind, request_fingerprint, created_ms
                """,
                (
                    user_id,
                    action.request_id,
                    kind.value,
                    request_fingerprint,
                    now_ms,
                ),
            )
            row = await inserted.fetchone()
            if row is None:
                existing = await self._load_action_row(conn, user_id, action.request_id)
                if existing.request_fingerprint != request_fingerprint:
                    raise RequestIdConflict(
                        "request_id was reused with a different fingerprint"
                    )
                stored = await self._load_action(conn, user_id, action.request_id)
                return existing, stored, False
            for index, leg in enumerate(action.legs):
                payload = leg_to_payload(leg)
                await conn.execute(
                    """
                    INSERT INTO engine_legs (
                        leg_id, user_id, request_id, account_ref, exchange_code,
                        status, version, last_sequence, last_attempt_state,
                        position, leg, initial_leg
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                    )
                    """,
                    (
                        leg.leg_id,
                        user_id,
                        action.request_id,
                        leg.account_ref,
                        leg.exchange_code,
                        leg.status.value,
                        leg.version,
                        leg.last_sequence,
                        _last_attempt_state(leg),
                        index,
                        Jsonb(payload),
                        Jsonb(payload),
                    ),
                )
                if self._fail_create_on_leg_index == index:
                    self._fail_create_on_leg_index = None
                    raise InjectedTestFailure("injected create failure")
                await conn.execute(
                    """
                    INSERT INTO engine_leg_orders (leg_id, spec, created_ms)
                    VALUES (%s, %s, %s)
                    """,
                    (leg.leg_id, Jsonb(spec_to_payload(specs[leg.leg_id])), now_ms),
                )
            if self._fail_create_after_specs:
                self._fail_create_after_specs = False
                raise InjectedTestFailure("injected create failure")
            record = _action_record(row)
            return record, await self._load_action(conn, user_id, action.request_id), True

        return await self._run(_create)

    async def get_action(self, user_id: str, request_id: UUID) -> tuple[ActionRecord, Action]:
        async def _get(conn: AsyncConnection) -> tuple[ActionRecord, Action]:
            record = await self._load_action_row(conn, user_id, request_id)
            return record, await self._load_action(conn, user_id, request_id)

        return await self._run(_get)

    async def get_leg(self, user_id: str, leg_id: UUID) -> Leg:
        async def _get(conn: AsyncConnection) -> Leg:
            result = await conn.execute(
                """
                SELECT leg
                FROM engine_legs
                WHERE user_id = %s AND leg_id = %s
                """,
                (user_id, leg_id),
            )
            row = await result.fetchone()
            if row is None:
                raise NotFound("leg was not found")
            return _leg_from_stored(row["leg"])

        return await self._run(_get)

    async def list_events(self, user_id: str, leg_id: UUID) -> list[EventRecord]:
        async def _list(conn: AsyncConnection) -> list[EventRecord]:
            owned = await conn.execute(
                """
                SELECT 1
                FROM engine_legs
                WHERE user_id = %s AND leg_id = %s
                """,
                (user_id, leg_id),
            )
            if await owned.fetchone() is None:
                raise NotFound("leg was not found")
            result = await conn.execute(
                """
                SELECT leg_id, sequence, event_type, payload, recorded_ms,
                       resulting_status, resulting_version
                FROM engine_events
                WHERE leg_id = %s
                ORDER BY sequence
                """,
                (leg_id,),
            )
            return [_event_record(row) for row in await result.fetchall()]

        return await self._run(_list)

    async def apply_event(self, leg_id: UUID, event: EngineEvent, now_ms: int) -> Leg:
        """System-level, engine internal. Never call with an id that came from a
        client without first reading the leg through get_leg(user_id, leg_id).
        """

        async def _apply(conn: AsyncConnection) -> Leg:
            result = await conn.execute(
                """
                SELECT leg, last_sequence
                FROM engine_legs
                WHERE leg_id = %s
                FOR UPDATE
                """,
                (leg_id,),
            )
            row = await result.fetchone()
            if row is None:
                raise NotFound("leg was not found")
            current = _leg_from_stored(row["leg"])
            payload = event_to_payload(event)
            if current.last_sequence > 0 and event.sequence == current.last_sequence:
                stored = await conn.execute(
                    """
                    SELECT payload
                    FROM engine_events
                    WHERE leg_id = %s AND sequence = %s
                    """,
                    (leg_id, event.sequence),
                )
                stored_row = await stored.fetchone()
                if stored_row is None:
                    raise EventConflict("stored sequence has no event row")
                if payloads_equal(stored_row["payload"], payload):
                    return current
                raise EventConflict("sequence was reused with a different payload")
            updated = apply(current, event)
            if _unchanged(current, updated):
                return current
            await conn.execute(
                """
                UPDATE engine_legs
                SET status = %s,
                    version = %s,
                    last_sequence = %s,
                    last_attempt_state = %s,
                    leg = %s
                WHERE leg_id = %s
                """,
                (
                    updated.status.value,
                    updated.version,
                    updated.last_sequence,
                    _last_attempt_state(updated),
                    Jsonb(leg_to_payload(updated)),
                    leg_id,
                ),
            )
            if self._fail_apply_between_writes:
                self._fail_apply_between_writes = False
                raise InjectedTestFailure("injected apply failure")
            await conn.execute(
                """
                INSERT INTO engine_events (
                    leg_id, sequence, event_type, payload, recorded_ms,
                    resulting_status, resulting_version
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    leg_id,
                    event.sequence,
                    type(event).__name__,
                    Jsonb(payload),
                    now_ms,
                    updated.status.value,
                    updated.version,
                ),
            )
            return updated

        return await self._run(_apply)

    async def get_order_spec(self, user_id: str, leg_id: UUID) -> OrderSpec:
        async def _get(conn: AsyncConnection) -> OrderSpec:
            result = await conn.execute(
                """
                SELECT o.spec
                FROM engine_leg_orders AS o
                JOIN engine_legs AS l ON l.leg_id = o.leg_id
                WHERE l.user_id = %s AND o.leg_id = %s
                """,
                (user_id, leg_id),
            )
            row = await result.fetchone()
            if row is None:
                raise NotFound("leg was not found")
            return _order_spec_from_stored(row["spec"])

        return await self._run(_get)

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
        async def _get(conn: AsyncConnection) -> LegSpec:
            result = await conn.execute(
                """
                SELECT o.spec
                FROM engine_leg_orders AS o
                JOIN engine_legs AS l ON l.leg_id = o.leg_id
                WHERE l.user_id = %s AND o.leg_id = %s
                """,
                (user_id, leg_id),
            )
            row = await result.fetchone()
            if row is None:
                raise NotFound("leg was not found")
            return _leg_spec_from_stored(row["spec"])

        return await self._run(_get)

    async def get_leg_specs(
        self, user_id: str, request_id: UUID
    ) -> dict[UUID, LegSpec]:
        async def _get(conn: AsyncConnection) -> dict[UUID, LegSpec]:
            owned = await conn.execute(
                """
                SELECT 1
                FROM engine_actions
                WHERE user_id = %s AND request_id = %s
                """,
                (user_id, request_id),
            )
            if await owned.fetchone() is None:
                raise NotFound("action was not found")
            result = await conn.execute(
                """
                SELECT o.leg_id, o.spec
                FROM engine_leg_orders AS o
                JOIN engine_legs AS l ON l.leg_id = o.leg_id
                WHERE l.user_id = %s AND l.request_id = %s
                """,
                (user_id, request_id),
            )
            found: dict[UUID, LegSpec] = {}
            for row in await result.fetchall():
                found[row["leg_id"]] = _leg_spec_from_stored(row["spec"])
            action = await self._load_action(conn, user_id, request_id)
            if set(found) != {leg.leg_id for leg in action.legs}:
                raise StorageIntegrityError(_INTEGRITY_MESSAGE)
            return found

        return await self._run(_get)

    async def list_pending_open_actions(self, limit: int) -> list[PendingActionRef]:
        _check_pending_limit(limit)

        async def _list(conn: AsyncConnection) -> list[PendingActionRef]:
            # An index for this read will be added later by a reviewed migration.
            result = await conn.execute(
                """
                SELECT a.user_id, a.request_id, a.created_ms
                FROM engine_actions AS a
                WHERE a.kind = 'OPEN'
                  AND EXISTS (
                    SELECT 1
                    FROM engine_legs AS l
                    WHERE l.user_id = a.user_id
                      AND l.request_id = a.request_id
                      AND l.status = 'PENDING'
                  )
                ORDER BY a.created_ms, a.request_id
                LIMIT %s
                """,
                (limit,),
            )
            found: list[PendingActionRef] = []
            for row in await result.fetchall():
                found.append(
                    PendingActionRef(
                        user_id=row["user_id"],
                        request_id=UUID(str(row["request_id"])),
                        created_ms=int(row["created_ms"]),
                    )
                )
            return found

        return await self._run(_list)

    async def list_open_attempts_for_recovery(self) -> list[OpenAttempt]:
        async def _list(conn: AsyncConnection) -> list[OpenAttempt]:
            result = await conn.execute(
                """
                SELECT user_id, request_id, leg
                FROM engine_legs
                WHERE last_attempt_state IN ('SENDING', 'UNCLEAR')
                """
            )
            found: list[OpenAttempt] = []
            for row in await result.fetchall():
                found.append(
                    OpenAttempt(
                        user_id=row["user_id"],
                        request_id=row["request_id"],
                        leg=_leg_from_stored(row["leg"]),
                    )
                )
            return found

        return await self._run(_list)

    async def list_open_legs_for_tracking(self) -> list[TrackedLeg]:
        async def _list(conn: AsyncConnection) -> list[TrackedLeg]:
            result = await conn.execute(
                """
                SELECT user_id, request_id, leg
                FROM engine_legs
                WHERE status IN ('OPEN', 'PARTIALLY_FILLED')
                  AND last_attempt_state = 'PLACED'
                ORDER BY leg_id
                """
            )
            found: list[TrackedLeg] = []
            for row in await result.fetchall():
                found.append(
                    TrackedLeg(
                        user_id=row["user_id"],
                        request_id=row["request_id"],
                        leg=_leg_from_stored(row["leg"]),
                    )
                )
            return found

        return await self._run(_list)

    async def list_inflight_open_legs(
        self, exchange_code: str, account_ref: str
    ) -> list[InflightOpenLeg]:
        async def _list(conn: AsyncConnection) -> list[InflightOpenLeg]:
            result = await conn.execute(
                """
                SELECT l.user_id, l.leg, o.spec
                FROM engine_legs AS l
                JOIN engine_actions AS a
                  ON a.user_id = l.user_id AND a.request_id = l.request_id
                JOIN engine_leg_orders AS o ON o.leg_id = l.leg_id
                WHERE l.exchange_code = %s
                  AND l.account_ref = %s
                  AND l.status IN ('SENDING', 'UNCLEAR', 'NEEDS_REVIEW')
                  AND a.kind = 'OPEN'
                ORDER BY l.leg_id
                """,
                (exchange_code, account_ref),
            )
            found: list[InflightOpenLeg] = []
            for row in await result.fetchall():
                spec = _leg_spec_from_stored(row["spec"])
                if not isinstance(spec, OrderSpec):
                    continue
                found.append(
                    InflightOpenLeg(
                        user_id=row["user_id"],
                        leg=_leg_from_stored(row["leg"]),
                        spec=spec,
                    )
                )
            return found

        return await self._run(_list)

    async def _run(self, work: Callable[[AsyncConnection], Any]) -> Any:
        try:
            async with self._connect() as conn:
                conn.row_factory = dict_row
                conn.prepare_threshold = None
                async with conn.transaction():
                    await conn.execute(
                        "SELECT set_config('lock_timeout', %s, true)",
                        (f"{self._lock_timeout_s}s",),
                    )
                    await conn.execute(
                        "SELECT set_config('statement_timeout', %s, true)",
                        (f"{self._statement_timeout_s}s",),
                    )
                    return await work(conn)
        except TradingError:
            raise
        except InjectedTestFailure:
            raise
        except (
            LockNotAvailable,
            QueryCanceled,
            DeadlockDetected,
            SerializationFailure,
            psycopg.OperationalError,
            psycopg.InterfaceError,
        ):
            raise StorageBusy(_BUSY_MESSAGE) from None
        except UniqueViolation as exc:
            if getattr(exc.diag, "constraint_name", None) == "engine_legs_pkey":
                raise LegIdConflict("leg_id is already stored") from None
            raise StorageIntegrityError(_INTEGRITY_MESSAGE) from None
        except psycopg.Error:
            raise StorageIntegrityError(_INTEGRITY_MESSAGE) from None
        except (ConnectionError, TimeoutError, OSError):
            raise StorageBusy(_BUSY_MESSAGE) from None
        except Exception:
            raise StorageIntegrityError(_INTEGRITY_MESSAGE) from None

    async def _load_action_row(
        self, conn: AsyncConnection, user_id: str, request_id: UUID
    ) -> ActionRecord:
        result = await conn.execute(
            """
            SELECT user_id, request_id, kind, request_fingerprint, created_ms
            FROM engine_actions
            WHERE user_id = %s AND request_id = %s
            """,
            (user_id, request_id),
        )
        row = await result.fetchone()
        if row is None:
            raise NotFound("action was not found")
        return _action_record(row)

    async def _load_action(
        self, conn: AsyncConnection, user_id: str, request_id: UUID
    ) -> Action:
        result = await conn.execute(
            """
            SELECT leg
            FROM engine_legs
            WHERE user_id = %s AND request_id = %s
            ORDER BY position
            """,
            (user_id, request_id),
        )
        legs = tuple(_leg_from_stored(row["leg"]) for row in await result.fetchall())
        if not legs:
            raise NotFound("action was not found")
        return Action(request_id=request_id, legs=legs)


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


def _action_record(row: dict[str, Any]) -> ActionRecord:
    return ActionRecord(
        user_id=row["user_id"],
        request_id=row["request_id"],
        kind=RequestType(row["kind"]),
        request_fingerprint=row["request_fingerprint"],
        created_ms=row["created_ms"],
    )


def _event_record(row: dict[str, Any]) -> EventRecord:
    payload = row["payload"]
    try:
        event_from_payload(payload)
    except Exception:
        raise StorageIntegrityError(_INTEGRITY_MESSAGE) from None
    return EventRecord(
        leg_id=row["leg_id"],
        sequence=row["sequence"],
        event_type=row["event_type"],
        payload=payload,
        recorded_ms=row["recorded_ms"],
        resulting_status=row["resulting_status"],
        resulting_version=row["resulting_version"],
    )


def _leg_spec_from_stored(payload: object) -> LegSpec:
    try:
        if not isinstance(payload, dict):
            raise StorageIntegrityError(_INTEGRITY_MESSAGE)
        return leg_spec_from_payload(payload)
    except StorageIntegrityError:
        raise
    except Exception:
        raise StorageIntegrityError(_INTEGRITY_MESSAGE) from None


def _order_spec_from_stored(payload: object) -> OrderSpec:
    spec = _leg_spec_from_stored(payload)
    if not isinstance(spec, OrderSpec):
        raise NotFound("leg was not found")
    return spec


def _leg_from_stored(payload: object) -> Leg:
    try:
        if not isinstance(payload, dict):
            raise StorageIntegrityError(_INTEGRITY_MESSAGE)
        return leg_from_payload(payload)
    except StorageIntegrityError:
        raise
    except Exception:
        raise StorageIntegrityError(_INTEGRITY_MESSAGE) from None


def _last_attempt_state(leg: Leg) -> str | None:
    if not leg.attempts:
        return None
    return leg.attempts[-1].state.value


def _unchanged(before: Leg, after: Leg) -> bool:
    return (
        after.version == before.version
        and after.last_sequence == before.last_sequence
        and after.status is before.status
    )
