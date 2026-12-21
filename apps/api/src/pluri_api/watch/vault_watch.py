"""Watch vault equity membership for one account."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Protocol

from pluri_api.domain.errors import ValidationFailed
from pluri_api.exchanges.hyperliquid.state_events import parse_vault_equities
from pluri_api.watch.models import (
    PollResult,
    PollStatus,
    Severity,
    WatchAccount,
    WatchEvent,
    WatchKind,
)
from pluri_api.watch.sinks import AlertSink
from pluri_api.watch.state_common import (
    Clock,
    day_bucket,
    digest_key,
    make_event,
    remember_bounded,
)


class VaultReader(Protocol):
    async def fetch_vaults(self, address: str) -> object:
        """Return the raw userVaultEquities reply."""


@dataclass
class VaultCursor:
    known: dict[str, None] = field(default_factory=dict)
    baselined: bool = False
    consecutive_failures: int = 0
    blind_reported: bool = False


class VaultWatcher:
    """Poll userVaultEquities. The first success is a silent baseline."""

    def __init__(
        self,
        reader: VaultReader,
        sink: AlertSink,
        clock: Clock,
        blind_after: int = 3,
    ) -> None:
        self._reader = reader
        self._sink = sink
        self._clock = clock
        self._blind_after = blind_after

    async def poll(self, account: WatchAccount, cursor: VaultCursor) -> PollResult:
        try:
            raw = await self._reader.fetch_vaults(account.address)
        except asyncio.CancelledError:
            raise
        except Exception:
            return await self._read_failed(account, cursor)

        now = self._clock()
        try:
            addresses = parse_vault_equities(raw)
        except (ValidationFailed, Exception):
            events = [
                make_event(
                    account,
                    WatchKind.STATE_UNPARSEABLE,
                    Severity.HIGH,
                    now,
                    digest_key("vaults_unparseable", day_bucket(now)),
                )
            ]
            return await self._emit_keep_known(cursor, events)

        current: dict[str, None] = {}
        events = []
        for address in addresses:
            key = digest_key(address)
            remember_bounded(current, key)
            if cursor.baselined and key not in cursor.known:
                events.append(
                    make_event(
                        account,
                        WatchKind.VAULT_POSITION_NEW,
                        Severity.HIGH,
                        now,
                        key,
                    )
                )
        try:
            await self._sink.emit(events)
        except asyncio.CancelledError:
            raise
        except Exception:
            return PollResult(status=PollStatus.SINK_FAILED, events_emitted=())
        cursor.known = current
        cursor.baselined = True
        cursor.consecutive_failures = 0
        cursor.blind_reported = False
        return PollResult(status=PollStatus.OK, events_emitted=tuple(events))

    async def _emit_keep_known(self, cursor: VaultCursor, events: list[WatchEvent]) -> PollResult:
        try:
            await self._sink.emit(events)
        except asyncio.CancelledError:
            raise
        except Exception:
            return PollResult(status=PollStatus.SINK_FAILED, events_emitted=())
        cursor.consecutive_failures = 0
        cursor.blind_reported = False
        return PollResult(status=PollStatus.OK, events_emitted=tuple(events))

    async def _read_failed(self, account: WatchAccount, cursor: VaultCursor) -> PollResult:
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
