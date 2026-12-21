"""Ledger poll cursor. The boundary set holds keys at one timestamp only."""

from __future__ import annotations

from dataclasses import dataclass, field

from pluri_api.exchanges.hyperliquid.ledger_events import LedgerRecord

_UNPLACED_LIMIT = 1000


@dataclass
class LedgerCursor:
    """Start of the next fetch, plus keys already reported at exactly since_ms.

    The caller builds a new cursor with since_ms equal to the time the account
    was connected, so older history is not alerted. Items with no usable time
    are remembered by digest in unplaced_seen.
    """

    since_ms: int
    boundary_keys: set[str] = field(default_factory=set)
    unplaced_seen: dict[str, None] = field(default_factory=dict)
    consecutive_failures: int = 0
    blind_reported: bool = False

    def record_key(self, record: LedgerRecord) -> str:
        return record.item_digest

    def keep(self, record: LedgerRecord) -> bool:
        key = self.record_key(record)
        if not record.time_known:
            return key not in self.unplaced_seen
        if record.time_ms > self.since_ms:
            return True
        return record.time_ms == self.since_ms and key not in self.boundary_keys

    def remember_unplaced(self, digest: str) -> None:
        if digest in self.unplaced_seen:
            return
        self.unplaced_seen[digest] = None
        while len(self.unplaced_seen) > _UNPLACED_LIMIT:
            oldest = next(iter(self.unplaced_seen))
            del self.unplaced_seen[oldest]

    def advance(
        self,
        records: list[LedgerRecord],
        extra_keys: set[str] | None = None,
        unplaced_digests: list[str] | None = None,
    ) -> None:
        extra = extra_keys or set()
        known = [record for record in records if record.time_known]
        if known or extra:
            largest = max((record.time_ms for record in known), default=self.since_ms)
            if largest < self.since_ms:
                largest = self.since_ms
            keys = {self.record_key(record) for record in known if record.time_ms == largest}
            if largest == self.since_ms:
                keys |= self.boundary_keys
            keys |= extra
            self.since_ms = largest
            self.boundary_keys = keys
        for digest in unplaced_digests or []:
            self.remember_unplaced(digest)
