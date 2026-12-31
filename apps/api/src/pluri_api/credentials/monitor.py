"""Credential audit monitor. Not scheduled and never opens a secret."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from pluri_api.credentials.store import AuditCount, CredentialWorkerStore
from pluri_api.watch.models import Severity

# VERIFY: tune on testnet usage
WINDOW_S = 600
DECRYPT_VOLUME_LIMIT = 120
INVALIDATION_WINDOW_S = 3600
INVALIDATION_LIMIT = 3
CONNECT_WINDOW_S = 3600
CONNECT_LIMIT = 10
_AMBIGUOUS_LIMIT = 500
_SENT_CAP = 10_000

ClockMs = Callable[[], int]


class SecurityAlertKind(StrEnum):
    DECRYPT_FROM_NON_WORKER = "DECRYPT_FROM_NON_WORKER"
    AMBIGUOUS_ACTIVE = "AMBIGUOUS_ACTIVE"
    DECRYPT_VOLUME_HIGH = "DECRYPT_VOLUME_HIGH"
    REPEATED_INVALIDATION = "REPEATED_INVALIDATION"
    CONNECT_BURST = "CONNECT_BURST"
    MONITOR_BLIND = "MONITOR_BLIND"


@dataclass(frozen=True)
class SecurityAlert:
    """One security alert. Repr and str never show ids, keys, or addresses."""

    kind: SecurityAlertKind
    severity: Severity
    user_id: str
    account_id: UUID | None
    count: int
    window_s: int
    dedupe_key: str

    def __repr__(self) -> str:
        return "SecurityAlert()"

    def __str__(self) -> str:
        return "SecurityAlert()"


class AlertSink(Protocol):
    """Receives one alert. May raise."""

    async def send(self, alert: SecurityAlert) -> None: ...


class InMemorySecurityAlertSink:
    """TEST DOUBLE. Keeps alerts in a list and can be told to fail."""

    def __init__(self) -> None:
        self.alerts: list[SecurityAlert] = []
        self._fail = False

    def arm_failure(self) -> None:
        """TEST ONLY. Sends fail until failure is cleared."""
        self._fail = True

    def clear_failure(self) -> None:
        """TEST ONLY."""
        self._fail = False

    async def send(self, alert: SecurityAlert) -> None:
        if self._fail:
            raise RuntimeError("alert sink failed")
        self.alerts.append(alert)

    def __repr__(self) -> str:
        return "InMemorySecurityAlertSink()"

    def __str__(self) -> str:
        return "InMemorySecurityAlertSink()"


@dataclass(frozen=True)
class MonitorCounts:
    alerts_sent: int
    alerts_failed: int
    suppressed: int
    errors: int

    def __repr__(self) -> str:
        return "MonitorCounts()"

    def __str__(self) -> str:
        return "MonitorCounts()"


class CredentialMonitor:
    """One audit pass. Not started by the application."""

    def __init__(
        self,
        store: CredentialWorkerStore,
        sink: AlertSink,
        clock_ms: ClockMs,
    ) -> None:
        self._store = store
        self._sink = sink
        self._clock_ms = clock_ms
        self._sent: OrderedDict[str, None] = OrderedDict()
        self._blind_streak = 0

    async def run_once(self) -> MonitorCounts:
        now = self._clock_ms()
        sent = 0
        failed = 0
        suppressed = 0
        errors = 0
        read_failed = False
        short: list[AuditCount] = []
        long: list[AuditCount] = []
        try:
            short = await self._store.audit_counts(_since(now, WINDOW_S))
        except asyncio.CancelledError:
            raise
        except Exception:
            short = []
            errors += 1
            read_failed = True
        try:
            long = await self._store.audit_counts(_since(now, INVALIDATION_WINDOW_S))
        except asyncio.CancelledError:
            raise
        except Exception:
            long = []
            errors += 1
            read_failed = True
        found, detector_errors = self._non_worker(short, now)
        errors += detector_errors
        for alert in found:
            sent, failed, suppressed = await self._emit(
                alert, sent, failed, suppressed
            )
        try:
            ambiguous = await self._store.list_ambiguous_accounts(_AMBIGUOUS_LIMIT)
        except asyncio.CancelledError:
            raise
        except Exception:
            ambiguous = []
            errors += 1
            read_failed = True
        for item in ambiguous:
            alert = _alert(
                SecurityAlertKind.AMBIGUOUS_ACTIVE,
                Severity.HIGH,
                item.user_id,
                item.account_id,
                item.active_credential_count,
                WINDOW_S,
                now,
            )
            sent, failed, suppressed = await self._emit(
                alert, sent, failed, suppressed
            )
        found, detector_errors = self._volume(short, now)
        errors += detector_errors
        for alert in found:
            sent, failed, suppressed = await self._emit(
                alert, sent, failed, suppressed
            )
        found, detector_errors = self._invalidations(long, now)
        errors += detector_errors
        for alert in found:
            sent, failed, suppressed = await self._emit(
                alert, sent, failed, suppressed
            )
        found, detector_errors = self._connects(long, now)
        errors += detector_errors
        for alert in found:
            sent, failed, suppressed = await self._emit(
                alert, sent, failed, suppressed
            )
        if read_failed:
            self._blind_streak += 1
        else:
            self._blind_streak = 0
        if self._blind_streak >= 3:
            alert = _alert(
                SecurityAlertKind.MONITOR_BLIND,
                Severity.HIGH,
                "SYSTEM",
                None,
                self._blind_streak,
                3600,
                now,
            )
            sent, failed, suppressed = await self._emit(
                alert, sent, failed, suppressed
            )
        return MonitorCounts(
            alerts_sent=sent,
            alerts_failed=failed,
            suppressed=suppressed,
            errors=errors,
        )

    def _non_worker(
        self, rows: list[AuditCount], now: int
    ) -> tuple[list[SecurityAlert], int]:
        found: list[SecurityAlert] = []
        try:
            for row in rows:
                if row.action != "SESSION_OPEN" or row.actor_kind == "WORKER":
                    continue
                if row.count < 1:
                    continue
                found.append(
                    _alert(
                        SecurityAlertKind.DECRYPT_FROM_NON_WORKER,
                        Severity.HIGH,
                        row.user_id,
                        row.account_id,
                        row.count,
                        WINDOW_S,
                        now,
                    )
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            return [], 1
        return found, 0

    def _volume(
        self, rows: list[AuditCount], now: int
    ) -> tuple[list[SecurityAlert], int]:
        totals: dict[tuple[UUID, str], int] = {}
        try:
            for row in rows:
                if row.action != "SESSION_OPEN":
                    continue
                key = (row.account_id, row.user_id)
                totals[key] = totals.get(key, 0) + row.count
            found: list[SecurityAlert] = []
            for (account_id, user_id), count in totals.items():
                if count <= DECRYPT_VOLUME_LIMIT:
                    continue
                found.append(
                    _alert(
                        SecurityAlertKind.DECRYPT_VOLUME_HIGH,
                        Severity.MEDIUM,
                        user_id,
                        account_id,
                        count,
                        WINDOW_S,
                        now,
                    )
                )
            return found, 0
        except asyncio.CancelledError:
            raise
        except Exception:
            return [], 1

    def _invalidations(
        self, rows: list[AuditCount], now: int
    ) -> tuple[list[SecurityAlert], int]:
        totals: dict[tuple[UUID, str], int] = {}
        try:
            for row in rows:
                if row.action != "INVALIDATE":
                    continue
                key = (row.account_id, row.user_id)
                totals[key] = totals.get(key, 0) + row.count
            found: list[SecurityAlert] = []
            for (account_id, user_id), count in totals.items():
                if count < INVALIDATION_LIMIT:
                    continue
                found.append(
                    _alert(
                        SecurityAlertKind.REPEATED_INVALIDATION,
                        Severity.MEDIUM,
                        user_id,
                        account_id,
                        count,
                        INVALIDATION_WINDOW_S,
                        now,
                    )
                )
            return found, 0
        except asyncio.CancelledError:
            raise
        except Exception:
            return [], 1

    def _connects(
        self, rows: list[AuditCount], now: int
    ) -> tuple[list[SecurityAlert], int]:
        totals: dict[str, int] = {}
        try:
            for row in rows:
                if row.action != "CREATE_ACCOUNT":
                    continue
                totals[row.user_id] = totals.get(row.user_id, 0) + row.count
            found: list[SecurityAlert] = []
            for user_id, count in totals.items():
                if count <= CONNECT_LIMIT:
                    continue
                found.append(
                    _alert(
                        SecurityAlertKind.CONNECT_BURST,
                        Severity.MEDIUM,
                        user_id,
                        None,
                        count,
                        CONNECT_WINDOW_S,
                        now,
                    )
                )
            return found, 0
        except asyncio.CancelledError:
            raise
        except Exception:
            return [], 1

    async def _emit(
        self,
        alert: SecurityAlert,
        sent: int,
        failed: int,
        suppressed: int,
    ) -> tuple[int, int, int]:
        try:
            if alert.dedupe_key in self._sent:
                return sent, failed, suppressed + 1
            try:
                await self._sink.send(alert)
            except asyncio.CancelledError:
                raise
            except Exception:
                return sent, failed + 1, suppressed
            self._remember(alert.dedupe_key)
            return sent + 1, failed, suppressed
        except asyncio.CancelledError:
            raise
        except Exception:
            return sent, failed, suppressed

    def _remember(self, key: str) -> None:
        if key in self._sent:
            self._sent.move_to_end(key)
            return
        self._sent[key] = None
        while len(self._sent) > _SENT_CAP:
            self._sent.popitem(last=False)

    def __repr__(self) -> str:
        return "CredentialMonitor()"

    def __str__(self) -> str:
        return "CredentialMonitor()"


def _since(now_ms: int, window_s: int) -> int:
    start = now_ms - window_s * 1000
    return 0 if start < 0 else start


def _alert(
    kind: SecurityAlertKind,
    severity: Severity,
    user_id: str,
    account_id: UUID | None,
    count: int,
    window_s: int,
    now_ms: int,
) -> SecurityAlert:
    bucket = now_ms // (window_s * 1000)
    token = user_id if account_id is None else str(account_id)
    return SecurityAlert(
        kind=kind,
        severity=severity,
        user_id=user_id,
        account_id=account_id,
        count=count,
        window_s=window_s,
        dedupe_key=f"{kind}:{token}:{bucket}",
    )
