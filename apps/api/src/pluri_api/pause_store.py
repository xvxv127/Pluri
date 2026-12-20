"""Pause flag store. Memory and Postgres share the same rules.

Authorization is not decided here. The store records the actor. E5 will
enforce who may call. Errors carry class names only.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Any, Protocol

import psycopg
from psycopg import AsyncConnection
from psycopg.errors import (
    DeadlockDetected,
    LockNotAvailable,
    QueryCanceled,
    SerializationFailure,
)
from psycopg.rows import dict_row

from pluri_api.pause_errors import (
    PauseIntegrityError,
    PauseInvalidInput,
    PauseStateUnknown,
    PauseStorageBusy,
    PauseStoreError,
)

REASON_RE = re.compile(r"^[A-Z0-9_]{1,64}$")
ACTOR_KINDS = frozenset({"USER", "OPERATOR", "SYSTEM"})
ConnectFactory = Callable[[], AbstractAsyncContextManager[AsyncConnection]]

_BUSY = (
    LockNotAvailable,
    QueryCanceled,
    DeadlockDetected,
    SerializationFailure,
    psycopg.OperationalError,
    psycopg.InterfaceError,
)


@dataclass(frozen=True)
class PauseState:
    global_paused: bool
    user_paused: bool
    global_reason: str
    user_reason: str

    def __repr__(self) -> str:
        return "PauseState()"

    def __str__(self) -> str:
        return "PauseState()"


@dataclass(frozen=True)
class PauseEvent:
    occurred_ms: int
    scope: str
    user_id: str | None
    paused: bool
    reason_code: str
    actor_kind: str
    actor_id: str | None

    def __repr__(self) -> str:
        return "PauseEvent()"

    def __str__(self) -> str:
        return "PauseEvent()"


class PauseStore(Protocol):
    async def get_state(self, user_id: str) -> PauseState:
        """Read global and per-user pause. Missing global raises PauseStateUnknown."""

    async def set_global(
        self,
        paused: bool,
        reason_code: str,
        actor_kind: str,
        actor_id: str | None,
        now_ms: int,
    ) -> None:
        """Write the global flag and its event in one transaction."""

    async def set_user(
        self,
        user_id: str,
        paused: bool,
        reason_code: str,
        actor_kind: str,
        actor_id: str | None,
        now_ms: int,
    ) -> None:
        """Write one user flag and its event in one transaction."""

    async def list_events(self) -> tuple[PauseEvent, ...]:
        """Return recorded events. Values stay off reprs."""


def validate_reason_code(reason_code: str) -> None:
    if not isinstance(reason_code, str) or REASON_RE.fullmatch(reason_code) is None:
        raise PauseInvalidInput()


def validate_actor(actor_kind: str, actor_id: str | None) -> None:
    if actor_kind not in ACTOR_KINDS:
        raise PauseInvalidInput()
    if actor_id is None:
        return
    if not isinstance(actor_id, str) or not (1 <= len(actor_id) <= 128):
        raise PauseInvalidInput()


def validate_user_id(user_id: str) -> None:
    if not isinstance(user_id, str) or not (1 <= len(user_id) <= 128):
        raise PauseInvalidInput()


def validate_now_ms(now_ms: int) -> None:
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        raise PauseInvalidInput()


def validate_paused(paused: bool) -> None:
    if not isinstance(paused, bool):
        raise PauseInvalidInput()


class MemoryPauseStore:
    """In-memory pause store. TEST DOUBLE. Same rules as the Postgres store."""

    def __init__(self, *, seed_global: bool = True) -> None:
        self._global: dict[str, object] | None = None
        self._users: dict[str, dict[str, object]] = {}
        self._events: list[PauseEvent] = []
        if seed_global:
            self._global = {
                "paused": False,
                "reason_code": "INITIAL",
                "changed_ms": 0,
                "changed_by_kind": "SYSTEM",
                "changed_by_id": None,
            }
            self._events.append(
                PauseEvent(0, "GLOBAL", None, False, "INITIAL", "SYSTEM", None)
            )

    def drop_global_for_test(self) -> None:
        """TEST ONLY. Remove the global row so fail-closed can be proven."""
        self._global = None

    async def get_state(self, user_id: str) -> PauseState:
        validate_user_id(user_id)
        if self._global is None:
            raise PauseStateUnknown()
        user_row = self._users.get(user_id)
        return PauseState(
            global_paused=bool(self._global["paused"]),
            user_paused=bool(user_row["paused"]) if user_row is not None else False,
            global_reason=str(self._global["reason_code"]),
            user_reason=str(user_row["reason_code"]) if user_row is not None else "NONE",
        )

    async def set_global(
        self,
        paused: bool,
        reason_code: str,
        actor_kind: str,
        actor_id: str | None,
        now_ms: int,
    ) -> None:
        validate_paused(paused)
        validate_reason_code(reason_code)
        validate_actor(actor_kind, actor_id)
        validate_now_ms(now_ms)
        if self._global is None:
            raise PauseStateUnknown()
        self._global = {
            "paused": paused,
            "reason_code": reason_code,
            "changed_ms": now_ms,
            "changed_by_kind": actor_kind,
            "changed_by_id": actor_id,
        }
        self._events.append(
            PauseEvent(now_ms, "GLOBAL", None, paused, reason_code, actor_kind, actor_id)
        )

    async def set_user(
        self,
        user_id: str,
        paused: bool,
        reason_code: str,
        actor_kind: str,
        actor_id: str | None,
        now_ms: int,
    ) -> None:
        validate_user_id(user_id)
        validate_paused(paused)
        validate_reason_code(reason_code)
        validate_actor(actor_kind, actor_id)
        validate_now_ms(now_ms)
        self._users[user_id] = {
            "paused": paused,
            "reason_code": reason_code,
            "changed_ms": now_ms,
            "changed_by_kind": actor_kind,
            "changed_by_id": actor_id,
        }
        self._events.append(
            PauseEvent(now_ms, "USER", user_id, paused, reason_code, actor_kind, actor_id)
        )

    async def list_events(self) -> tuple[PauseEvent, ...]:
        return tuple(self._events)


class PostgresPauseStore:
    """Postgres pause store. Each call uses one explicit transaction."""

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

    async def get_state(self, user_id: str) -> PauseState:
        validate_user_id(user_id)

        async def _read(conn: AsyncConnection) -> PauseState:
            global_row = await conn.execute(
                """
                SELECT paused, reason_code
                  FROM pause_flags
                 WHERE scope = 'GLOBAL'
                """
            )
            found = await global_row.fetchone()
            if found is None:
                raise PauseStateUnknown()
            user_row = await conn.execute(
                """
                SELECT paused, reason_code
                  FROM pause_flags
                 WHERE scope = 'USER' AND user_id = %s
                """,
                (user_id,),
            )
            user_found = await user_row.fetchone()
            return PauseState(
                global_paused=bool(found["paused"]),
                user_paused=bool(user_found["paused"]) if user_found is not None else False,
                global_reason=str(found["reason_code"]),
                user_reason=(
                    str(user_found["reason_code"]) if user_found is not None else "NONE"
                ),
            )

        return await self._run(_read)

    async def set_global(
        self,
        paused: bool,
        reason_code: str,
        actor_kind: str,
        actor_id: str | None,
        now_ms: int,
    ) -> None:
        validate_paused(paused)
        validate_reason_code(reason_code)
        validate_actor(actor_kind, actor_id)
        validate_now_ms(now_ms)

        async def _write(conn: AsyncConnection) -> None:
            updated = await conn.execute(
                """
                UPDATE pause_flags
                   SET paused = %s,
                       reason_code = %s,
                       changed_ms = %s,
                       changed_by_kind = %s,
                       changed_by_id = %s
                 WHERE scope = 'GLOBAL'
                """,
                (paused, reason_code, now_ms, actor_kind, actor_id),
            )
            if updated.rowcount != 1:
                raise PauseStateUnknown()
            await conn.execute(
                """
                INSERT INTO pause_events (
                    occurred_ms, scope, user_id, paused, reason_code, actor_kind, actor_id
                ) VALUES (%s, 'GLOBAL', NULL, %s, %s, %s, %s)
                """,
                (now_ms, paused, reason_code, actor_kind, actor_id),
            )

        await self._run(_write)

    async def set_user(
        self,
        user_id: str,
        paused: bool,
        reason_code: str,
        actor_kind: str,
        actor_id: str | None,
        now_ms: int,
    ) -> None:
        validate_user_id(user_id)
        validate_paused(paused)
        validate_reason_code(reason_code)
        validate_actor(actor_kind, actor_id)
        validate_now_ms(now_ms)

        async def _write(conn: AsyncConnection) -> None:
            existing = await conn.execute(
                """
                SELECT 1
                  FROM pause_flags
                 WHERE scope = 'USER' AND user_id = %s
                """,
                (user_id,),
            )
            if await existing.fetchone() is None:
                await conn.execute(
                    """
                    INSERT INTO pause_flags (
                        scope, user_id, paused, reason_code, changed_ms,
                        changed_by_kind, changed_by_id
                    ) VALUES ('USER', %s, %s, %s, %s, %s, %s)
                    """,
                    (user_id, paused, reason_code, now_ms, actor_kind, actor_id),
                )
            else:
                await conn.execute(
                    """
                    UPDATE pause_flags
                       SET paused = %s,
                           reason_code = %s,
                           changed_ms = %s,
                           changed_by_kind = %s,
                           changed_by_id = %s
                     WHERE scope = 'USER' AND user_id = %s
                    """,
                    (paused, reason_code, now_ms, actor_kind, actor_id, user_id),
                )
            await conn.execute(
                """
                INSERT INTO pause_events (
                    occurred_ms, scope, user_id, paused, reason_code, actor_kind, actor_id
                ) VALUES (%s, 'USER', %s, %s, %s, %s, %s)
                """,
                (now_ms, user_id, paused, reason_code, actor_kind, actor_id),
            )

        await self._run(_write)

    async def list_events(self) -> tuple[PauseEvent, ...]:
        async def _read(conn: AsyncConnection) -> tuple[PauseEvent, ...]:
            result = await conn.execute(
                """
                SELECT occurred_ms, scope, user_id, paused, reason_code,
                       actor_kind, actor_id
                  FROM pause_events
                 ORDER BY id
                """
            )
            rows = await result.fetchall()
            return tuple(
                PauseEvent(
                    int(row["occurred_ms"]),
                    str(row["scope"]),
                    None if row["user_id"] is None else str(row["user_id"]),
                    bool(row["paused"]),
                    str(row["reason_code"]),
                    str(row["actor_kind"]),
                    None if row["actor_id"] is None else str(row["actor_id"]),
                )
                for row in rows
            )

        return await self._run(_read)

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
        except PauseStoreError:
            raise
        except _BUSY:
            raise PauseStorageBusy() from None
        except psycopg.Error:
            raise PauseIntegrityError() from None
        except (ConnectionError, TimeoutError, OSError):
            raise PauseStorageBusy() from None
        except Exception:
            raise PauseIntegrityError() from None
