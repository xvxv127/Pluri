"""Shared helpers for the account-state watchers. Digests are never logged."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from datetime import UTC, datetime

from pluri_api.watch.models import Severity, WatchAccount, WatchEvent, WatchKind

Clock = Callable[[], int]
_DAY_MS = 86_400_000
_REPORTED_LIMIT = 1000
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def digest_key(*parts: str) -> str:
    material = "\n".join(parts).encode()
    return hashlib.sha256(material).hexdigest()


def day_bucket(now_ms: int) -> str:
    return str(now_ms // _DAY_MS)


def datetime_to_ms(value: datetime) -> int:
    delta = value - _EPOCH
    return delta.days * _DAY_MS + delta.seconds * 1000 + delta.microseconds // 1000


def remember_bounded(store: dict[str, None], key: str) -> None:
    if key in store:
        return
    store[key] = None
    while len(store) > _REPORTED_LIMIT:
        oldest = next(iter(store))
        del store[oldest]


def make_event(
    account: WatchAccount,
    kind: WatchKind,
    severity: Severity,
    time_ms: int,
    event_key: str,
) -> WatchEvent:
    return WatchEvent(
        account_ref=account.account_ref,
        kind=kind,
        severity=severity,
        time_ms=time_ms,
        event_key=event_key,
    )
