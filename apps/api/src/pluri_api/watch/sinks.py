"""Alert sinks. The logging sink writes only kind and severity."""

from __future__ import annotations

import logging
from typing import Protocol

from pluri_api.watch.models import WatchEvent

logger = logging.getLogger(__name__)


class AlertSink(Protocol):
    async def emit(self, events: list[WatchEvent]) -> None:
        """Accept one batch of watcher events."""


class InMemoryAlertSink:
    """TEST ONLY. Keeps every emitted batch in memory."""

    def __init__(self) -> None:
        self.batches: list[list[WatchEvent]] = []

    async def emit(self, events: list[WatchEvent]) -> None:
        self.batches.append(list(events))

    @property
    def events(self) -> list[WatchEvent]:
        found: list[WatchEvent] = []
        for batch in self.batches:
            found.extend(batch)
        return found


class LoggingAlertSink:
    """Log only kind and severity. No account, key, or time."""

    async def emit(self, events: list[WatchEvent]) -> None:
        for event in events:
            logger.info("watch %s %s", event.kind.value, event.severity.value)
