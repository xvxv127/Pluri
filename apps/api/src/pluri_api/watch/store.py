"""Watcher cursor and alert store. Memory and Postgres share the same rules."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from pluri_api.domain.errors import ValidationFailed
from pluri_api.watch.models import WatchEvent

WATCHERS = frozenset({"LEDGER", "AGENTS", "STAKING", "VAULTS"})
_ACCOUNT_REF = re.compile(r"^.{1,128}$")
_EVENT_KEY = re.compile(r"^[0-9a-f]{64}$")
_KIND = re.compile(r"^[A-Z0-9_]{1,64}$")
_OUTBOX_LIMIT = 500


class CursorConflict(Exception):
    """The cursor row_version did not match. The message carries no details."""

    def __init__(self) -> None:
        super().__init__("cursor conflict")


@dataclass(frozen=True)
class StoredCursor:
    state: dict[str, object]
    row_version: int


@dataclass(frozen=True)
class StoredAlert:
    id: int
    account_ref: str
    kind: str
    severity: str
    event_time_ms: int
    event_key: str
    created_ms: int
    delivered_ms: int | None
    attempts: int
    last_attempt_ms: int | None


class WatchStore(Protocol):
    async def load_cursor(self, account_ref: str, watcher: str) -> StoredCursor | None:
        """Return the stored cursor, or None when it has never been saved."""

    async def save_cursor(
        self,
        account_ref: str,
        watcher: str,
        state: dict[str, object],
        expected_row_version: int | None,
    ) -> int:
        """Insert or update. A version mismatch raises CursorConflict."""

    async def insert_alerts(self, events: Sequence[WatchEvent], now_ms: int) -> int:
        """Insert new alerts. Duplicate keys are ignored. Return the new-row count."""

    async def list_undelivered(self, limit: int) -> list[StoredAlert]:
        """Undelivered alerts, oldest first."""

    async def record_attempt(self, alert_id: int, now_ms: int) -> None:
        """Increase attempts for one alert."""

    async def mark_delivered(self, alert_id: int, now_ms: int) -> None:
        """Set delivered_ms once."""


class MemoryWatchStore:
    """In-memory store with the same conflict, dedupe, and outbox rules."""

    def __init__(self) -> None:
        self._cursors: dict[tuple[str, str], StoredCursor] = {}
        self._alerts: list[StoredAlert] = []
        self._next_id = 1

    async def load_cursor(self, account_ref: str, watcher: str) -> StoredCursor | None:
        _check_cursor_id(account_ref, watcher)
        found = self._cursors.get((account_ref, watcher))
        if found is None:
            return None
        return StoredCursor(state=dict(found.state), row_version=found.row_version)

    async def save_cursor(
        self,
        account_ref: str,
        watcher: str,
        state: dict[str, object],
        expected_row_version: int | None,
    ) -> int:
        _check_cursor_id(account_ref, watcher)
        _check_state(state)
        key = (account_ref, watcher)
        current = self._cursors.get(key)
        if expected_row_version is None:
            if current is not None:
                raise CursorConflict()
            stored = StoredCursor(state=dict(state), row_version=0)
            self._cursors[key] = stored
            return 0
        if current is None or current.row_version != expected_row_version:
            raise CursorConflict()
        nxt = expected_row_version + 1
        self._cursors[key] = StoredCursor(state=dict(state), row_version=nxt)
        return nxt

    async def insert_alerts(self, events: Sequence[WatchEvent], now_ms: int) -> int:
        _check_ms(now_ms)
        added = 0
        seen = {(row.account_ref, row.event_key) for row in self._alerts}
        for event in events:
            _check_event(event)
            key = (event.account_ref, event.event_key)
            if key in seen:
                continue
            seen.add(key)
            self._alerts.append(
                StoredAlert(
                    id=self._next_id,
                    account_ref=event.account_ref,
                    kind=event.kind.value,
                    severity=event.severity.value,
                    event_time_ms=event.time_ms,
                    event_key=event.event_key,
                    created_ms=now_ms,
                    delivered_ms=None,
                    attempts=0,
                    last_attempt_ms=None,
                )
            )
            self._next_id += 1
            added += 1
        return added

    async def list_undelivered(self, limit: int) -> list[StoredAlert]:
        _check_limit(limit)
        pending = [row for row in self._alerts if row.delivered_ms is None]
        pending.sort(key=lambda row: (row.created_ms, row.id))
        return pending[:limit]

    async def record_attempt(self, alert_id: int, now_ms: int) -> None:
        _check_ms(now_ms)
        index = self._index(alert_id)
        row = self._alerts[index]
        self._alerts[index] = StoredAlert(
            id=row.id,
            account_ref=row.account_ref,
            kind=row.kind,
            severity=row.severity,
            event_time_ms=row.event_time_ms,
            event_key=row.event_key,
            created_ms=row.created_ms,
            delivered_ms=row.delivered_ms,
            attempts=row.attempts + 1,
            last_attempt_ms=now_ms,
        )

    async def mark_delivered(self, alert_id: int, now_ms: int) -> None:
        _check_ms(now_ms)
        index = self._index(alert_id)
        row = self._alerts[index]
        if row.delivered_ms is not None:
            return
        self._alerts[index] = StoredAlert(
            id=row.id,
            account_ref=row.account_ref,
            kind=row.kind,
            severity=row.severity,
            event_time_ms=row.event_time_ms,
            event_key=row.event_key,
            created_ms=row.created_ms,
            delivered_ms=now_ms,
            attempts=row.attempts,
            last_attempt_ms=row.last_attempt_ms,
        )

    def _index(self, alert_id: int) -> int:
        if isinstance(alert_id, bool) or not isinstance(alert_id, int) or alert_id < 1:
            raise ValidationFailed("alert id is invalid")
        for index, row in enumerate(self._alerts):
            if row.id == alert_id:
                return index
        raise ValidationFailed("alert id is invalid")


def _check_cursor_id(account_ref: str, watcher: str) -> None:
    if not isinstance(account_ref, str) or _ACCOUNT_REF.fullmatch(account_ref) is None:
        raise ValidationFailed("account ref is invalid")
    if watcher not in WATCHERS:
        raise ValidationFailed("watcher is not supported")


def _check_state(state: object) -> None:
    if not isinstance(state, dict):
        raise ValidationFailed("cursor state is invalid")


def _check_event(event: WatchEvent) -> None:
    if _EVENT_KEY.fullmatch(event.event_key) is None:
        raise ValidationFailed("event key is invalid")
    if _KIND.fullmatch(event.kind.value) is None:
        raise ValidationFailed("event kind is invalid")


def _check_ms(now_ms: int) -> None:
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        raise ValidationFailed("time is invalid")


def _check_limit(limit: int) -> None:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > _OUTBOX_LIMIT:
        raise ValidationFailed("limit is invalid")
