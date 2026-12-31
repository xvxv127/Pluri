"""Security outbox types, validation, and sinks. Nothing here sends mail."""

from __future__ import annotations

import json
import math
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from pluri_api.credentials.monitor import SecurityAlert
from pluri_api.credentials.notices import CredentialNotice
from pluri_api.watch.models import Severity

_DETAIL_KEYS = frozenset({"days_left", "window_s", "count"})
_DETAIL_MAX_BYTES = 2048
_LIST_LIMIT_MAX = 200
_KINDS = frozenset({"NOTICE", "ALERT"})
_SEVERITIES = frozenset({Severity.LOW.value, Severity.MEDIUM.value, Severity.HIGH.value})
_PAYLOAD_KIND = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_")
ClockMs = Callable[[], int]


class OutboxStoreError(Exception):
    """Outbox store failure. The message never carries a value."""

    def __init__(self) -> None:
        super().__init__("outbox store failed")


@dataclass(frozen=True)
class OutboxDraft:
    """Fields written on enqueue. No id and no status."""

    kind: str
    dedupe_key: str
    user_id: str
    payload_kind: str
    severity: str | None
    detail: dict[str, int | float]

    def __repr__(self) -> str:
        return "OutboxDraft()"

    def __str__(self) -> str:
        return "OutboxDraft()"


@dataclass(frozen=True)
class OutboxItem:
    """One stored outbox row. Repr and str never show ids."""

    id: UUID
    kind: str
    dedupe_key: str
    user_id: str
    payload_kind: str
    severity: str | None
    detail: dict[str, int | float]
    status: str
    attempts: int
    created_ms: int
    next_attempt_ms: int
    sent_ms: int | None

    def __repr__(self) -> str:
        return "OutboxItem()"

    def __str__(self) -> str:
        return "OutboxItem()"


class OutboxStore(Protocol):
    """Stores and reads security notices and alerts. Does not send them."""

    async def enqueue(self, item: OutboxDraft, now_ms: int) -> bool: ...

    async def list_due(self, now_ms: int, limit: int) -> list[OutboxItem]: ...

    async def mark_sent(self, item_id: UUID, now_ms: int) -> None: ...

    async def record_failure(
        self, item_id: UUID, retry_at_ms: int, max_attempts: int
    ) -> None: ...


def check_now_ms(now_ms: int) -> None:
    """Reject a bad timestamp. The message never carries a value."""
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        raise ValueError("now_ms must be a non-negative whole number")


def check_retry_at_ms(retry_at_ms: int) -> None:
    """Reject a bad retry time. The message never carries a value."""
    if isinstance(retry_at_ms, bool) or not isinstance(retry_at_ms, int) or retry_at_ms < 0:
        raise ValueError("retry_at_ms must be a non-negative whole number")


def check_max_attempts(max_attempts: int) -> None:
    """Reject a bad attempt cap. The message never carries a value."""
    if (
        isinstance(max_attempts, bool)
        or not isinstance(max_attempts, int)
        or max_attempts < 1
    ):
        raise ValueError("max_attempts must be a positive whole number")


def check_list_limit(limit: int) -> None:
    """Reject a list limit outside 1..200. The message never carries a value."""
    if (
        isinstance(limit, bool)
        or not isinstance(limit, int)
        or limit < 1
        or limit > _LIST_LIMIT_MAX
    ):
        raise ValueError("limit must be between 1 and 200")


def check_detail(detail: object) -> dict[str, int | float]:
    """Accept only allowlisted numbers. The message never echoes a value."""
    if not isinstance(detail, dict):
        raise ValueError("detail is not allowed")
    cleaned: dict[str, int | float] = {}
    for key, value in detail.items():
        if key not in _DETAIL_KEYS:
            raise ValueError("detail is not allowed")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("detail is not allowed")
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("detail is not allowed")
        cleaned[key] = value
    encoded = json.dumps(cleaned, separators=(",", ":"), sort_keys=True).encode("utf-8")
    if len(encoded) > _DETAIL_MAX_BYTES:
        raise ValueError("detail is not allowed")
    return cleaned


def check_draft(item: OutboxDraft) -> OutboxDraft:
    """Validate a draft before any write. The message never echoes a value."""
    if not isinstance(item, OutboxDraft):
        raise ValueError("outbox item is not allowed")
    if item.kind not in _KINDS:
        raise ValueError("outbox item is not allowed")
    if not _bounded_text(item.dedupe_key, 1, 256):
        raise ValueError("outbox item is not allowed")
    if not _bounded_text(item.user_id, 1, 128):
        raise ValueError("outbox item is not allowed")
    if not _payload_kind(item.payload_kind):
        raise ValueError("outbox item is not allowed")
    if item.kind == "NOTICE" and item.severity is not None:
        raise ValueError("outbox item is not allowed")
    if item.kind == "ALERT" and item.severity not in _SEVERITIES:
        raise ValueError("outbox item is not allowed")
    detail = check_detail(item.detail)
    return OutboxDraft(
        kind=item.kind,
        dedupe_key=item.dedupe_key,
        user_id=item.user_id,
        payload_kind=item.payload_kind,
        severity=item.severity,
        detail=detail,
    )


def copy_item(item: OutboxItem) -> OutboxItem:
    return OutboxItem(
        id=item.id,
        kind=item.kind,
        dedupe_key=item.dedupe_key,
        user_id=item.user_id,
        payload_kind=item.payload_kind,
        severity=item.severity,
        detail=dict(item.detail),
        status=item.status,
        attempts=item.attempts,
        created_ms=item.created_ms,
        next_attempt_ms=item.next_attempt_ms,
        sent_ms=item.sent_ms,
    )


def detail_from_stored(raw: object) -> dict[str, int | float]:
    if not isinstance(raw, Mapping):
        raise OutboxStoreError()
    cleaned: dict[str, int | float] = {}
    for key, value in raw.items():
        if not isinstance(key, str):
            raise OutboxStoreError()
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            number = _as_number(value)
            if number is None:
                raise OutboxStoreError()
            cleaned[key] = number
        else:
            cleaned[key] = value
    return check_detail(cleaned)


class OutboxNoticeSink:
    """Writes a notice into the outbox. Duplicate keys count as success."""

    def __init__(self, store: OutboxStore, clock: ClockMs | None = None) -> None:
        self._store = store
        self._clock = clock if clock is not None else _now_ms

    async def send(self, notice: CredentialNotice) -> None:
        detail: dict[str, int | float] = {}
        if notice.days_left is not None:
            detail["days_left"] = notice.days_left
        draft = OutboxDraft(
            kind="NOTICE",
            dedupe_key=notice.dedupe_key,
            user_id=notice.user_id,
            payload_kind=notice.kind.value,
            severity=None,
            detail=detail,
        )
        await self._store.enqueue(draft, self._clock())

    def __repr__(self) -> str:
        return "OutboxNoticeSink()"

    def __str__(self) -> str:
        return "OutboxNoticeSink()"


class OutboxAlertSink:
    """Writes an alert into the outbox. Duplicate keys count as success."""

    def __init__(self, store: OutboxStore, clock: ClockMs | None = None) -> None:
        self._store = store
        self._clock = clock if clock is not None else _now_ms

    async def send(self, alert: SecurityAlert) -> None:
        draft = OutboxDraft(
            kind="ALERT",
            dedupe_key=alert.dedupe_key,
            user_id=alert.user_id,
            payload_kind=alert.kind.value,
            severity=alert.severity.value,
            detail={"count": alert.count, "window_s": alert.window_s},
        )
        await self._store.enqueue(draft, self._clock())

    def __repr__(self) -> str:
        return "OutboxAlertSink()"

    def __str__(self) -> str:
        return "OutboxAlertSink()"


def _bounded_text(value: object, low: int, high: int) -> bool:
    return isinstance(value, str) and low <= len(value) <= high


def _payload_kind(value: object) -> bool:
    if not isinstance(value, str) or not (1 <= len(value) <= 64):
        return False
    if value[0] not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        return False
    return all(char in _PAYLOAD_KIND for char in value)


def _as_number(value: object) -> int | float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        as_float = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not math.isfinite(as_float):
        return None
    if as_float.is_integer():
        return int(as_float)
    return as_float


def _now_ms() -> int:
    return time.time_ns() // 1_000_000
