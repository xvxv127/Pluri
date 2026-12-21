"""Poll one account's ledger and emit classified events.

The caller must run only one poll per account at a time.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Protocol

from pluri_api.exchanges.hyperliquid.ledger_events import LedgerRecord, parse_ledger_reply
from pluri_api.watch.classify import classify
from pluri_api.watch.cursor import LedgerCursor
from pluri_api.watch.models import (
    PollResult,
    PollStatus,
    Severity,
    WatchAccount,
    WatchEvent,
    WatchKind,
    watcher_event_key,
)
from pluri_api.watch.sinks import AlertSink

Clock = Callable[[], int]
_WATCHER_KINDS = frozenset({WatchKind.PAGING_STUCK, WatchKind.PAGING_LIMIT})


class LedgerReader(Protocol):
    async def fetch(self, address: str, start_ms: int) -> object:
        """Return the raw ledger reply."""


class LedgerWatcher:
    """Fetch, page, classify, and emit. Reader errors stay inside poll."""

    def __init__(
        self,
        reader: LedgerReader,
        sink: AlertSink,
        clock: Clock,
        page_limit: int = 500,
        max_pages: int = 20,
        blind_after: int = 3,
    ) -> None:
        self._reader = reader
        self._sink = sink
        self._clock = clock
        self._page_limit = page_limit
        self._max_pages = max_pages
        self._blind_after = blind_after

    async def poll(self, account: WatchAccount, cursor: LedgerCursor) -> PollResult:
        try:
            records, paging_kind = await self._read_pages(account.address, cursor.since_ms)
        except asyncio.CancelledError:
            raise
        except Exception:
            return await self._read_failed(account, cursor)

        events = self._new_events(account, cursor, records, paging_kind)
        try:
            await self._sink.emit(events)
        except asyncio.CancelledError:
            raise
        except Exception:
            return PollResult(status=PollStatus.SINK_FAILED, events_emitted=())
        extra = {event.event_key for event in events if event.kind in _WATCHER_KINDS}
        cursor.advance(records, extra)
        cursor.consecutive_failures = 0
        cursor.blind_reported = False
        return PollResult(status=PollStatus.OK, events_emitted=tuple(events))

    async def _read_pages(
        self, address: str, start_ms: int
    ) -> tuple[list[LedgerRecord], WatchKind | None]:
        collected: list[LedgerRecord] = []
        start = start_ms
        pages = 0
        while True:
            pages += 1
            raw = await self._reader.fetch(address, start)
            records = parse_ledger_reply(raw)
            collected.extend(records)
            if len(raw) < self._page_limit:
                return collected, None
            times = [record.time_ms for record in records]
            largest = max(times) if times else start
            if largest == start:
                return collected, WatchKind.PAGING_STUCK
            if pages >= self._max_pages:
                return collected, WatchKind.PAGING_LIMIT
            start = largest

    def _new_events(
        self,
        account: WatchAccount,
        cursor: LedgerCursor,
        records: list[LedgerRecord],
        paging_kind: WatchKind | None,
    ) -> list[WatchEvent]:
        events: list[WatchEvent] = []
        seen: set[str] = set()
        for record in records:
            key = cursor.record_key(record)
            if key in seen or not cursor.keep(record):
                continue
            seen.add(key)
            kind, severity = classify(record, account.address)
            events.append(
                WatchEvent(
                    account_ref=account.account_ref,
                    kind=kind,
                    severity=severity,
                    time_ms=record.time_ms,
                    event_key=key,
                )
            )
        if paging_kind is not None:
            key = watcher_event_key(paging_kind, cursor.since_ms)
            if key not in cursor.boundary_keys:
                events.append(
                    WatchEvent(
                        account_ref=account.account_ref,
                        kind=paging_kind,
                        severity=Severity.HIGH,
                        time_ms=self._clock(),
                        event_key=key,
                    )
                )
        return events

    async def _read_failed(self, account: WatchAccount, cursor: LedgerCursor) -> PollResult:
        cursor.consecutive_failures += 1
        events: list[WatchEvent] = []
        if cursor.consecutive_failures >= self._blind_after and not cursor.blind_reported:
            now = self._clock()
            events.append(
                WatchEvent(
                    account_ref=account.account_ref,
                    kind=WatchKind.WATCH_BLIND,
                    severity=Severity.HIGH,
                    time_ms=now,
                    event_key=watcher_event_key(WatchKind.WATCH_BLIND, now),
                )
            )
            try:
                await self._sink.emit(events)
            except asyncio.CancelledError:
                raise
            except Exception:
                return PollResult(status=PollStatus.SINK_FAILED, events_emitted=())
            cursor.blind_reported = True
        return PollResult(status=PollStatus.READ_FAILED, events_emitted=tuple(events))
