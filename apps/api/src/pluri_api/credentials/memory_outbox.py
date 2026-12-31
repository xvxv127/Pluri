"""In-memory security outbox. TEST DOUBLE. Same rules as the Postgres store.

SIMULATED storage: nothing here is a database.
"""

from __future__ import annotations

import asyncio
from uuid import UUID, uuid4

from pluri_api.credentials.outbox import (
    OutboxDraft,
    OutboxItem,
    check_draft,
    check_list_limit,
    check_max_attempts,
    check_now_ms,
    check_retry_at_ms,
    copy_item,
)


class InMemoryOutboxStore:
    """TEST DOUBLE. In-process outbox with the same rules as Postgres."""

    def __init__(self) -> None:
        self._rows: dict[UUID, OutboxItem] = {}
        self._by_dedupe: dict[str, UUID] = {}
        self._lock = asyncio.Lock()
        self._fail = False

    def arm_failure(self) -> None:
        """TEST ONLY. Calls fail until failure is cleared."""
        self._fail = True

    def clear_failure(self) -> None:
        """TEST ONLY."""
        self._fail = False

    async def enqueue(self, item: OutboxDraft, now_ms: int) -> bool:
        check_now_ms(now_ms)
        draft = check_draft(item)
        async with self._lock:
            self._raise_if_armed()
            existing = self._by_dedupe.get(draft.dedupe_key)
            if existing is not None:
                return False
            item_id = uuid4()
            row = OutboxItem(
                id=item_id,
                kind=draft.kind,
                dedupe_key=draft.dedupe_key,
                user_id=draft.user_id,
                payload_kind=draft.payload_kind,
                severity=draft.severity,
                detail=dict(draft.detail),
                status="PENDING",
                attempts=0,
                created_ms=now_ms,
                next_attempt_ms=now_ms,
                sent_ms=None,
            )
            self._rows[item_id] = row
            self._by_dedupe[draft.dedupe_key] = item_id
            return True

    async def list_due(self, now_ms: int, limit: int) -> list[OutboxItem]:
        check_now_ms(now_ms)
        check_list_limit(limit)
        async with self._lock:
            self._raise_if_armed()
            due = [
                row
                for row in self._rows.values()
                if row.status == "PENDING" and row.next_attempt_ms <= now_ms
            ]
            due.sort(key=lambda row: (row.next_attempt_ms, str(row.id)))
            return [copy_item(row) for row in due[:limit]]

    async def mark_sent(self, item_id: UUID, now_ms: int) -> None:
        check_now_ms(now_ms)
        async with self._lock:
            self._raise_if_armed()
            row = self._rows.get(item_id)
            if row is None:
                raise ValueError("outbox item was not found")
            if row.status == "SENT":
                return
            if row.status not in {"PENDING", "FAILED"}:
                raise ValueError("outbox item is not allowed")
            self._rows[item_id] = OutboxItem(
                id=row.id,
                kind=row.kind,
                dedupe_key=row.dedupe_key,
                user_id=row.user_id,
                payload_kind=row.payload_kind,
                severity=row.severity,
                detail=dict(row.detail),
                status="SENT",
                attempts=row.attempts,
                created_ms=row.created_ms,
                next_attempt_ms=row.next_attempt_ms,
                sent_ms=now_ms,
            )

    async def record_failure(
        self, item_id: UUID, retry_at_ms: int, max_attempts: int
    ) -> None:
        check_retry_at_ms(retry_at_ms)
        check_max_attempts(max_attempts)
        async with self._lock:
            self._raise_if_armed()
            row = self._rows.get(item_id)
            if row is None:
                raise ValueError("outbox item was not found")
            if row.status == "SENT":
                return
            attempts = row.attempts + 1
            status = "PENDING" if attempts < max_attempts else "FAILED"
            self._rows[item_id] = OutboxItem(
                id=row.id,
                kind=row.kind,
                dedupe_key=row.dedupe_key,
                user_id=row.user_id,
                payload_kind=row.payload_kind,
                severity=row.severity,
                detail=dict(row.detail),
                status=status,
                attempts=attempts,
                created_ms=row.created_ms,
                next_attempt_ms=retry_at_ms,
                sent_ms=None,
            )

    def row(self, item_id: UUID) -> OutboxItem | None:
        """TEST ONLY. Return a copy of one row."""
        found = self._rows.get(item_id)
        if found is None:
            return None
        return copy_item(found)

    def _raise_if_armed(self) -> None:
        if self._fail:
            raise RuntimeError("outbox store failed")

    def __repr__(self) -> str:
        return "InMemoryOutboxStore()"

    def __str__(self) -> str:
        return "InMemoryOutboxStore()"
