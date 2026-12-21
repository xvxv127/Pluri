"""Watch staking summary changes for one account."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Protocol

from pluri_api.domain.errors import ValidationFailed
from pluri_api.exchanges.hyperliquid.state_events import StakingSnapshot, parse_staking_summary
from pluri_api.watch.models import (
    PollResult,
    PollStatus,
    Severity,
    WatchAccount,
    WatchEvent,
    WatchKind,
)
from pluri_api.watch.sinks import AlertSink
from pluri_api.watch.state_common import Clock, day_bucket, digest_key, make_event


class StakingReader(Protocol):
    async def fetch_staking(self, address: str) -> object:
        """Return the raw delegatorSummary reply."""


@dataclass
class StakingCursor:
    last: StakingSnapshot | None = None
    consecutive_failures: int = 0
    blind_reported: bool = False


class StakingWatcher:
    """Poll delegatorSummary. The first success is a silent baseline."""

    def __init__(
        self,
        reader: StakingReader,
        sink: AlertSink,
        clock: Clock,
        blind_after: int = 3,
    ) -> None:
        self._reader = reader
        self._sink = sink
        self._clock = clock
        self._blind_after = blind_after

    async def poll(self, account: WatchAccount, cursor: StakingCursor) -> PollResult:
        try:
            raw = await self._reader.fetch_staking(account.address)
        except asyncio.CancelledError:
            raise
        except Exception:
            return await self._read_failed(account, cursor)

        now = self._clock()
        try:
            snapshot = parse_staking_summary(raw)
        except (ValidationFailed, Exception):
            events = [
                make_event(
                    account,
                    WatchKind.STATE_UNPARSEABLE,
                    Severity.HIGH,
                    now,
                    digest_key("staking_unparseable", day_bucket(now)),
                )
            ]
            return await self._emit_keep_last(cursor, events)

        events = []
        previous = cursor.last
        if previous is not None:
            if snapshot.delegated > previous.delegated:
                events.append(
                    make_event(
                        account,
                        WatchKind.STAKING_DELEGATED_UP,
                        Severity.MEDIUM,
                        now,
                        _snapshot_key(WatchKind.STAKING_DELEGATED_UP, snapshot),
                    )
                )
            pending_up = (
                snapshot.total_pending_withdrawal > previous.total_pending_withdrawal
                or snapshot.n_pending_withdrawals > previous.n_pending_withdrawals
            )
            if pending_up:
                events.append(
                    make_event(
                        account,
                        WatchKind.STAKING_WITHDRAWAL_PENDING,
                        Severity.MEDIUM,
                        now,
                        _snapshot_key(WatchKind.STAKING_WITHDRAWAL_PENDING, snapshot),
                    )
                )
        try:
            await self._sink.emit(events)
        except asyncio.CancelledError:
            raise
        except Exception:
            return PollResult(status=PollStatus.SINK_FAILED, events_emitted=())
        cursor.last = snapshot
        cursor.consecutive_failures = 0
        cursor.blind_reported = False
        return PollResult(status=PollStatus.OK, events_emitted=tuple(events))

    async def _emit_keep_last(self, cursor: StakingCursor, events: list[WatchEvent]) -> PollResult:
        try:
            await self._sink.emit(events)
        except asyncio.CancelledError:
            raise
        except Exception:
            return PollResult(status=PollStatus.SINK_FAILED, events_emitted=())
        cursor.consecutive_failures = 0
        cursor.blind_reported = False
        return PollResult(status=PollStatus.OK, events_emitted=tuple(events))

    async def _read_failed(self, account: WatchAccount, cursor: StakingCursor) -> PollResult:
        cursor.consecutive_failures += 1
        events = []
        if cursor.consecutive_failures >= self._blind_after and not cursor.blind_reported:
            now = self._clock()
            events.append(
                make_event(
                    account,
                    WatchKind.WATCH_BLIND,
                    Severity.HIGH,
                    now,
                    digest_key(WatchKind.WATCH_BLIND.value, str(now)),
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


def _snapshot_key(kind: WatchKind, snapshot: StakingSnapshot) -> str:
    return digest_key(
        kind.value,
        str(snapshot.delegated),
        str(snapshot.undelegated),
        str(snapshot.total_pending_withdrawal),
        str(snapshot.n_pending_withdrawals),
    )
