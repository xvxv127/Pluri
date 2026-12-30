"""Credential jobs. Nothing here is scheduled, wired, or sent to a user.

The expiry job never opens a secret. A restart may send each notice once
more. A future persistent sink must dedupe on CredentialNotice.dedupe_key.
"""

from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from uuid import UUID

from pluri_api.credentials.activation import ActivationOutcome, PendingCredentialActivator
from pluri_api.credentials.notices import CredentialNotice, NoticeKind, NoticeSink
from pluri_api.credentials.store import CredentialWorkerStore

PENDING_MAX_AGE_MS = 30 * 60 * 1000
RETRY_SPACING_MS = 60 * 1000
MAX_ACTIVATIONS_PER_RUN = 20
LIST_LIMIT = 200
WARN_DAYS = (14, 7, 3, 1)
_DAY_MS = 86_400_000
_SENT_CAP = 10_000
_WARN_STOP_DAYS = 14

ClockMs = Callable[[], int]
Job = Callable[[], Awaitable[object]]
Sleep = Callable[[float], Awaitable[None]]
Jitter = Callable[[], float]

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PendingRunCounts:
    expired: int
    activated: int
    invalidated: int
    retry_later: int
    nothing_to_do: int
    skipped_spacing: int
    errors: int

    def __repr__(self) -> str:
        return "PendingRunCounts()"

    def __str__(self) -> str:
        return "PendingRunCounts()"


@dataclass(frozen=True)
class ExpiryRunCounts:
    expired: int
    warned: int
    notice_failed: int
    no_expiry: int
    errors: int

    def __repr__(self) -> str:
        return "ExpiryRunCounts()"

    def __str__(self) -> str:
        return "ExpiryRunCounts()"


class CredentialJobs:
    """One pending pass and one expiry pass. Not started by the application."""

    def __init__(
        self,
        store: CredentialWorkerStore,
        activator: PendingCredentialActivator,
        sink: NoticeSink,
        clock_ms: ClockMs,
    ) -> None:
        self._store = store
        self._activator = activator
        self._sink = sink
        self._clock_ms = clock_ms
        self._attempts: dict[UUID, int] = {}
        self._sent: OrderedDict[str, None] = OrderedDict()
        self._retry_notices: list[CredentialNotice] = []

    async def run_pending_once(self) -> PendingRunCounts:
        now = self._clock_ms()
        expired = await self._store.expire_pending(now, PENDING_MAX_AGE_MS)
        pending = await self._store.list_pending_ids(LIST_LIMIT)
        pending_set = set(pending)
        self._attempts = {
            credential_id: attempted
            for credential_id, attempted in self._attempts.items()
            if credential_id in pending_set
        }
        activated = 0
        invalidated = 0
        retry_later = 0
        nothing_to_do = 0
        skipped_spacing = 0
        errors = 0
        attempted = 0
        for credential_id in pending:
            last = self._attempts.get(credential_id)
            if last is not None and now - last < RETRY_SPACING_MS:
                skipped_spacing += 1
                continue
            if attempted >= MAX_ACTIVATIONS_PER_RUN:
                break
            attempted += 1
            try:
                outcome = await self._activator.activate_pending(credential_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                errors += 1
                self._attempts[credential_id] = now
                continue
            if outcome is ActivationOutcome.NOTHING_TO_DO:
                nothing_to_do += 1
                continue
            self._attempts[credential_id] = now
            if outcome is ActivationOutcome.ACTIVATED:
                activated += 1
            elif outcome is ActivationOutcome.INVALIDATED:
                invalidated += 1
            else:
                retry_later += 1
        return PendingRunCounts(
            expired=expired,
            activated=activated,
            invalidated=invalidated,
            retry_later=retry_later,
            nothing_to_do=nothing_to_do,
            skipped_spacing=skipped_spacing,
            errors=errors,
        )

    async def run_expiry_once(self) -> ExpiryRunCounts:
        now = self._clock_ms()
        expired = 0
        warned = 0
        notice_failed = 0
        no_expiry = 0
        errors = 0
        _flushed, retry_failed = await self._flush_retries()
        notice_failed += retry_failed
        items = await self._store.list_active_expiries(LIST_LIMIT)
        for item in items:
            try:
                until = item.agent_valid_until_ms
                if until is None:
                    no_expiry += 1
                    continue
                if until <= now:
                    await self._store.invalidate(item.credential_id, "AGENT_EXPIRED", now)
                    expired += 1
                    notice = _notice(
                        NoticeKind.AGENT_EXPIRED,
                        item.user_id,
                        item.account_id,
                        item.credential_id,
                        0,
                        0,
                    )
                    if not await self._deliver(notice):
                        notice_failed += 1
                    continue
                days_left = (until - now) // _DAY_MS
                if days_left >= _WARN_STOP_DAYS:
                    break
                bucket = _warn_bucket(days_left)
                if bucket is None:
                    break
                notice = _notice(
                    NoticeKind.AGENT_EXPIRING_SOON,
                    item.user_id,
                    item.account_id,
                    item.credential_id,
                    days_left,
                    bucket,
                )
                if notice.dedupe_key in self._sent:
                    continue
                if await self._deliver(notice):
                    warned += 1
                else:
                    notice_failed += 1
            except asyncio.CancelledError:
                raise
            except Exception:
                errors += 1
        return ExpiryRunCounts(
            expired=expired,
            warned=warned,
            notice_failed=notice_failed,
            no_expiry=no_expiry,
            errors=errors,
        )

    async def _flush_retries(self) -> tuple[int, int]:
        sent = 0
        failed = 0
        remaining: list[CredentialNotice] = []
        for notice in self._retry_notices:
            if notice.dedupe_key in self._sent:
                continue
            if await self._deliver(notice):
                sent += 1
                continue
            remaining.append(notice)
            failed += 1
        self._retry_notices = remaining
        return sent, failed

    async def _deliver(self, notice: CredentialNotice) -> bool:
        if notice.dedupe_key in self._sent:
            return True
        try:
            await self._sink.send(notice)
        except asyncio.CancelledError:
            raise
        except Exception:
            if (
                notice.kind is NoticeKind.AGENT_EXPIRED
                and notice not in self._retry_notices
            ):
                self._retry_notices.append(notice)
            return False
        self._remember(notice.dedupe_key)
        self._retry_notices = [
            item for item in self._retry_notices if item.dedupe_key != notice.dedupe_key
        ]
        return True

    def _remember(self, key: str) -> None:
        if key in self._sent:
            self._sent.move_to_end(key)
            return
        self._sent[key] = None
        while len(self._sent) > _SENT_CAP:
            self._sent.popitem(last=False)

    def __repr__(self) -> str:
        return "CredentialJobs()"

    def __str__(self) -> str:
        return "CredentialJobs()"


class PeriodicRunner:
    """Runs one job at a time. Not started by the application."""

    async def run_forever(
        self,
        job: Job,
        interval_s: float,
        stop: asyncio.Event,
        sleep: Sleep | None = None,
        jitter: Jitter | None = None,
    ) -> None:
        wait = asyncio.sleep if sleep is None else sleep
        extra = _no_jitter if jitter is None else jitter
        while not stop.is_set():
            try:
                await job()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.error("JOB_FAILED")
            if stop.is_set():
                return
            delay = interval_s + extra()
            await _wait_or_stop(wait, delay, stop)

    def __repr__(self) -> str:
        return "PeriodicRunner()"

    def __str__(self) -> str:
        return "PeriodicRunner()"


def _warn_bucket(days_left: int) -> int | None:
    chosen: int | None = None
    for threshold in WARN_DAYS:
        if days_left < threshold and (chosen is None or threshold < chosen):
            chosen = threshold
    return chosen


def _notice(
    kind: NoticeKind,
    user_id: str,
    account_id: UUID,
    credential_id: UUID,
    days_left: int,
    bucket: int,
) -> CredentialNotice:
    return CredentialNotice(
        kind=kind,
        user_id=user_id,
        account_id=account_id,
        credential_id=credential_id,
        days_left=days_left,
        dedupe_key=f"{credential_id}:{kind}:{bucket}",
    )


def _no_jitter() -> float:
    return 0.0


async def _wait_or_stop(sleep: Sleep, delay: float, stop: asyncio.Event) -> None:
    sleeper = asyncio.create_task(sleep(delay))
    stopper = asyncio.create_task(stop.wait())
    try:
        done, pending = await asyncio.wait(
            {sleeper, stopper},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        for task in done:
            if task is sleeper:
                await task
    except asyncio.CancelledError:
        sleeper.cancel()
        stopper.cancel()
        raise
