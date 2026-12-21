"""Ledger poll cursor. The boundary set holds keys at one timestamp only."""

from __future__ import annotations

from dataclasses import dataclass, field

from pluri_api.exchanges.hyperliquid.ledger_events import LedgerRecord
from pluri_api.watch.models import ledger_event_key


@dataclass
class LedgerCursor:
    """Start of the next fetch, plus keys already reported at exactly since_ms.

    The caller builds a new cursor with since_ms equal to the time the account
    was connected, so older history is not alerted.
    """

    since_ms: int
    boundary_keys: set[str] = field(default_factory=set)
    consecutive_failures: int = 0
    blind_reported: bool = False

    def record_key(self, record: LedgerRecord) -> str:
        return ledger_event_key(record.hash, record.time_ms, record.delta_type)

    def keep(self, record: LedgerRecord) -> bool:
        key = self.record_key(record)
        if record.time_ms > self.since_ms:
            return True
        return record.time_ms == self.since_ms and key not in self.boundary_keys

    def advance(self, records: list[LedgerRecord], extra_keys: set[str] | None = None) -> None:
        extra = extra_keys or set()
        if not records and not extra:
            return
        largest = max((record.time_ms for record in records), default=self.since_ms)
        if largest < self.since_ms:
            largest = self.since_ms
        keys = {self.record_key(record) for record in records if record.time_ms == largest}
        if largest == self.since_ms:
            keys |= self.boundary_keys
        keys |= extra
        self.since_ms = largest
        self.boundary_keys = keys
