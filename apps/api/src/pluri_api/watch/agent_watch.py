"""Watch approved-key changes for one account. Fail closed on unknown agents."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Protocol

from pluri_api.domain.errors import ValidationFailed
from pluri_api.exchanges.hyperliquid.account import parse_extra_agents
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
    datetime_to_ms,
    day_bucket,
    digest_key,
    make_event,
    remember_bounded,
)


class AgentReader(Protocol):
    async def fetch_agents(self, address: str) -> object:
        """Return the raw extraAgents reply."""


@dataclass
class AgentCursor:
    """Keys of other agents already reported and still present."""

    reported_keys: dict[str, None] = field(default_factory=dict)
    missing_key: str | None = None
    consecutive_failures: int = 0
    blind_reported: bool = False


class AgentWatcher:
    """Poll extraAgents. Unknown agents and a missing own agent fail closed."""

    def __init__(
        self,
        reader: AgentReader,
        sink: AlertSink,
        clock: Clock,
        blind_after: int = 3,
    ) -> None:
        self._reader = reader
        self._sink = sink
        self._clock = clock
        self._blind_after = blind_after

    async def poll(
        self,
        account: WatchAccount,
        own_agent_address: str,
        cursor: AgentCursor,
    ) -> PollResult:
        try:
            raw = await self._reader.fetch_agents(account.address)
        except asyncio.CancelledError:
            raise
        except Exception:
            return await self._read_failed(account, cursor)

        now = self._clock()
        try:
            agents = parse_extra_agents(raw)
        except (ValidationFailed, Exception):
            events = [
                make_event(
                    account,
                    WatchKind.STATE_UNPARSEABLE,
                    Severity.HIGH,
                    now,
                    digest_key("agents_unparseable", day_bucket(now)),
                )
            ]
            return await self._emit_keep_keys(account, cursor, events)

        own = own_agent_address.lower()
        events = []
        present: list[str] = []
        own_ok = False
        for agent in agents:
            if agent.address == own:
                if datetime_to_ms(agent.valid_until) > now:
                    own_ok = True
                continue
            key = digest_key("agent_added", agent.address)
            present.append(key)
            if key not in cursor.reported_keys:
                events.append(
                    make_event(
                        account,
                        WatchKind.AGENT_ADDED,
                        Severity.HIGH,
                        now,
                        key,
                    )
                )
        missing_key = digest_key("our_agent_missing", account.account_ref, day_bucket(now))
        if not own_ok and cursor.missing_key != missing_key:
            events.append(
                make_event(
                    account,
                    WatchKind.OUR_AGENT_MISSING,
                    Severity.HIGH,
                    now,
                    missing_key,
                )
            )
        try:
            await self._sink.emit(events)
        except asyncio.CancelledError:
            raise
        except Exception:
            return PollResult(status=PollStatus.SINK_FAILED, events_emitted=())
        kept: dict[str, None] = {}
        present_set = set(present)
        for key in cursor.reported_keys:
            if key in present_set:
                remember_bounded(kept, key)
        for event in events:
            if event.kind is WatchKind.AGENT_ADDED:
                remember_bounded(kept, event.event_key)
        cursor.reported_keys = kept
        cursor.missing_key = None if own_ok else missing_key
        cursor.consecutive_failures = 0
        cursor.blind_reported = False
        return PollResult(status=PollStatus.OK, events_emitted=tuple(events))

    async def _emit_keep_keys(
        self,
        account: WatchAccount,
        cursor: AgentCursor,
        events: list[WatchEvent],
    ) -> PollResult:
        del account
        try:
            await self._sink.emit(events)
        except asyncio.CancelledError:
            raise
        except Exception:
            return PollResult(status=PollStatus.SINK_FAILED, events_emitted=())
        cursor.consecutive_failures = 0
        cursor.blind_reported = False
        return PollResult(status=PollStatus.OK, events_emitted=tuple(events))

    async def _read_failed(self, account: WatchAccount, cursor: AgentCursor) -> PollResult:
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
