"""Postgres security outbox. Each call uses one explicit transaction.

No secret columns exist. Errors carry class names only.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Any
from uuid import UUID

import psycopg
from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Json

from pluri_api.credentials.outbox import (
    OutboxDraft,
    OutboxItem,
    OutboxStoreError,
    check_draft,
    check_list_limit,
    check_max_attempts,
    check_now_ms,
    check_retry_at_ms,
    detail_from_stored,
)

ConnectFactory = Callable[[], AbstractAsyncContextManager[AsyncConnection]]

_BUSY = (
    psycopg.OperationalError,
    psycopg.InterfaceError,
)


class PostgresOutboxStore:
    """Postgres outbox store. The connect factory matches the credential store."""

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

    async def enqueue(self, item: OutboxDraft, now_ms: int) -> bool:
        check_now_ms(now_ms)
        draft = check_draft(item)

        async def _enqueue(conn: AsyncConnection) -> bool:
            result = await conn.execute(
                """
                INSERT INTO security_outbox (
                    kind, dedupe_key, user_id, payload_kind, severity, detail,
                    status, attempts, created_ms, next_attempt_ms, sent_ms
                ) VALUES (
                    %s, %s, %s, %s, %s, %s,
                    'PENDING', 0, %s, %s, NULL
                )
                ON CONFLICT (dedupe_key) DO NOTHING
                RETURNING id
                """,
                (
                    draft.kind,
                    draft.dedupe_key,
                    draft.user_id,
                    draft.payload_kind,
                    draft.severity,
                    Json(draft.detail),
                    now_ms,
                    now_ms,
                ),
            )
            row = await result.fetchone()
            return row is not None

        return await self._run(_enqueue)

    async def list_due(self, now_ms: int, limit: int) -> list[OutboxItem]:
        check_now_ms(now_ms)
        check_list_limit(limit)

        async def _list(conn: AsyncConnection) -> list[OutboxItem]:
            result = await conn.execute(
                """
                SELECT id, kind, dedupe_key, user_id, payload_kind, severity,
                       detail, status, attempts, created_ms, next_attempt_ms,
                       sent_ms
                  FROM security_outbox
                 WHERE status = 'PENDING'
                   AND next_attempt_ms <= %s
                 ORDER BY next_attempt_ms, id
                 LIMIT %s
                """,
                (now_ms, limit),
            )
            return [_item_from_row(row) for row in await result.fetchall()]

        return await self._run(_list)

    async def mark_sent(self, item_id: UUID, now_ms: int) -> None:
        check_now_ms(now_ms)

        async def _mark(conn: AsyncConnection) -> None:
            row = await _lock_row(conn, item_id)
            if row["status"] == "SENT":
                return
            if row["status"] not in {"PENDING", "FAILED"}:
                raise ValueError("outbox item is not allowed")
            await conn.execute(
                """
                UPDATE security_outbox
                   SET status = 'SENT', sent_ms = %s
                 WHERE id = %s
                """,
                (now_ms, item_id),
            )

        await self._run(_mark)

    async def record_failure(
        self, item_id: UUID, retry_at_ms: int, max_attempts: int
    ) -> None:
        check_retry_at_ms(retry_at_ms)
        check_max_attempts(max_attempts)

        async def _fail(conn: AsyncConnection) -> None:
            row = await _lock_row(conn, item_id)
            if row["status"] == "SENT":
                return
            attempts = int(row["attempts"]) + 1
            ends_pending = attempts < max_attempts
            if row["status"] == "FAILED":
                # FAILED -> PENDING is required before a later PENDING -> FAILED.
                await conn.execute(
                    """
                    UPDATE security_outbox
                       SET status = 'PENDING',
                           attempts = %s,
                           next_attempt_ms = %s
                     WHERE id = %s
                    """,
                    (attempts, retry_at_ms, item_id),
                )
                if not ends_pending:
                    await conn.execute(
                        """
                        UPDATE security_outbox
                           SET status = 'FAILED'
                         WHERE id = %s
                        """,
                        (item_id,),
                    )
                return
            if ends_pending:
                await conn.execute(
                    """
                    UPDATE security_outbox
                       SET attempts = %s, next_attempt_ms = %s
                     WHERE id = %s
                    """,
                    (attempts, retry_at_ms, item_id),
                )
                return
            await conn.execute(
                """
                UPDATE security_outbox
                   SET status = 'FAILED',
                       attempts = %s,
                       next_attempt_ms = %s
                 WHERE id = %s
                """,
                (attempts, retry_at_ms, item_id),
            )

        await self._run(_fail)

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
        except (OutboxStoreError, ValueError):
            raise
        except _BUSY:
            raise OutboxStoreError() from None
        except psycopg.Error:
            raise OutboxStoreError() from None
        except (ConnectionError, TimeoutError, OSError):
            raise OutboxStoreError() from None
        except Exception:
            raise OutboxStoreError() from None


async def _lock_row(conn: AsyncConnection, item_id: UUID) -> dict[str, Any]:
    result = await conn.execute(
        """
        SELECT id, status, attempts
          FROM security_outbox
         WHERE id = %s
         FOR UPDATE
        """,
        (item_id,),
    )
    row = await result.fetchone()
    if row is None:
        raise ValueError("outbox item was not found")
    return row


def _item_from_row(row: dict[str, Any]) -> OutboxItem:
    sent_ms = row["sent_ms"]
    return OutboxItem(
        id=row["id"],
        kind=row["kind"],
        dedupe_key=row["dedupe_key"],
        user_id=row["user_id"],
        payload_kind=row["payload_kind"],
        severity=row["severity"],
        detail=detail_from_stored(row["detail"]),
        status=row["status"],
        attempts=int(row["attempts"]),
        created_ms=int(row["created_ms"]),
        next_attempt_ms=int(row["next_attempt_ms"]),
        sent_ms=None if sent_ms is None else int(sent_ms),
    )
