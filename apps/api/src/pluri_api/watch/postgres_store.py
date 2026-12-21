"""Postgres watcher store. Parameterised SQL only. One transaction per call."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager
from typing import Any

from psycopg import AsyncConnection
from psycopg.errors import UniqueViolation
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from pluri_api.domain.errors import ValidationFailed
from pluri_api.watch.models import WatchEvent
from pluri_api.watch.store import (
    CursorConflict,
    StoredAlert,
    StoredCursor,
    _check_cursor_id,
    _check_event,
    _check_limit,
    _check_ms,
    _check_state,
)

ConnectFactory = Callable[[], AbstractAsyncContextManager[AsyncConnection]]


class PostgresWatchStore:
    """Postgres cursor and alert store."""

    def __init__(self, connect: ConnectFactory) -> None:
        self._connect = connect

    async def load_cursor(self, account_ref: str, watcher: str) -> StoredCursor | None:
        _check_cursor_id(account_ref, watcher)

        async def _load(conn: AsyncConnection) -> StoredCursor | None:
            result = await conn.execute(
                """
                SELECT state, row_version
                FROM watch_cursors
                WHERE account_ref = %s AND watcher = %s
                """,
                (account_ref, watcher),
            )
            row = await result.fetchone()
            if row is None:
                return None
            state = row["state"]
            if not isinstance(state, dict):
                raise ValidationFailed("cursor state is invalid")
            return StoredCursor(state=state, row_version=int(row["row_version"]))

        return await self._run(_load)

    async def save_cursor(
        self,
        account_ref: str,
        watcher: str,
        state: dict[str, object],
        expected_row_version: int | None,
    ) -> int:
        _check_cursor_id(account_ref, watcher)
        _check_state(state)

        async def _save(conn: AsyncConnection) -> int:
            if expected_row_version is None:
                try:
                    await conn.execute(
                        """
                        INSERT INTO watch_cursors (
                            account_ref, watcher, state, state_version, row_version, updated_ms
                        ) VALUES (%s, %s, %s, %s, %s, %s)
                        """,
                        (account_ref, watcher, Jsonb(state), 1, 0, 0),
                    )
                except UniqueViolation:
                    raise CursorConflict() from None
                return 0
            result = await conn.execute(
                """
                UPDATE watch_cursors
                SET state = %s, state_version = %s, row_version = %s, updated_ms = %s
                WHERE account_ref = %s AND watcher = %s AND row_version = %s
                RETURNING row_version
                """,
                (
                    Jsonb(state),
                    1,
                    expected_row_version + 1,
                    0,
                    account_ref,
                    watcher,
                    expected_row_version,
                ),
            )
            row = await result.fetchone()
            if row is None:
                raise CursorConflict()
            return int(row["row_version"])

        return await self._run(_save)

    async def insert_alerts(self, events: Sequence[WatchEvent], now_ms: int) -> int:
        _check_ms(now_ms)
        for event in events:
            _check_event(event)

        async def _insert(conn: AsyncConnection) -> int:
            added = 0
            for event in events:
                result = await conn.execute(
                    """
                    INSERT INTO watch_alerts (
                        account_ref, kind, severity, event_time_ms, event_key, created_ms
                    ) VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (account_ref, event_key) DO NOTHING
                    RETURNING id
                    """,
                    (
                        event.account_ref,
                        event.kind.value,
                        event.severity.value,
                        event.time_ms,
                        event.event_key,
                        now_ms,
                    ),
                )
                if await result.fetchone() is not None:
                    added += 1
            return added

        return await self._run(_insert)

    async def list_undelivered(self, limit: int) -> list[StoredAlert]:
        _check_limit(limit)

        async def _list(conn: AsyncConnection) -> list[StoredAlert]:
            result = await conn.execute(
                """
                SELECT id, account_ref, kind, severity, event_time_ms, event_key,
                       created_ms, delivered_ms, attempts, last_attempt_ms
                FROM watch_alerts
                WHERE delivered_ms IS NULL
                ORDER BY created_ms, id
                LIMIT %s
                """,
                (limit,),
            )
            return [_alert(row) for row in await result.fetchall()]

        return await self._run(_list)

    async def record_attempt(self, alert_id: int, now_ms: int) -> None:
        _check_ms(now_ms)
        _check_alert_id(alert_id)

        async def _attempt(conn: AsyncConnection) -> None:
            result = await conn.execute(
                """
                UPDATE watch_alerts
                SET attempts = attempts + 1, last_attempt_ms = %s
                WHERE id = %s
                RETURNING id
                """,
                (now_ms, alert_id),
            )
            if await result.fetchone() is None:
                raise ValidationFailed("alert id is invalid")

        await self._run(_attempt)

    async def mark_delivered(self, alert_id: int, now_ms: int) -> None:
        _check_ms(now_ms)
        _check_alert_id(alert_id)

        async def _deliver(conn: AsyncConnection) -> None:
            result = await conn.execute(
                """
                UPDATE watch_alerts
                SET delivered_ms = %s
                WHERE id = %s AND delivered_ms IS NULL
                RETURNING id
                """,
                (now_ms, alert_id),
            )
            if await result.fetchone() is not None:
                return
            check = await conn.execute(
                "SELECT delivered_ms FROM watch_alerts WHERE id = %s",
                (alert_id,),
            )
            row = await check.fetchone()
            if row is None:
                raise ValidationFailed("alert id is invalid")

        await self._run(_deliver)

    async def _run(self, work: Callable[[AsyncConnection], Any]) -> Any:
        async with self._connect() as conn:
            conn.row_factory = dict_row
            conn.prepare_threshold = None
            async with conn.transaction():
                return await work(conn)


def _alert(row: dict[str, Any]) -> StoredAlert:
    return StoredAlert(
        id=int(row["id"]),
        account_ref=str(row["account_ref"]),
        kind=str(row["kind"]),
        severity=str(row["severity"]),
        event_time_ms=int(row["event_time_ms"]),
        event_key=str(row["event_key"]),
        created_ms=int(row["created_ms"]),
        delivered_ms=None if row["delivered_ms"] is None else int(row["delivered_ms"]),
        attempts=int(row["attempts"]),
        last_attempt_ms=None if row["last_attempt_ms"] is None else int(row["last_attempt_ms"]),
    )


def _check_alert_id(alert_id: int) -> None:
    if isinstance(alert_id, bool) or not isinstance(alert_id, int) or alert_id < 1:
        raise ValidationFailed("alert id is invalid")
