"""In-process placement ledger. A restart loses it.

The engine must look up the latest attempt before creating a new client id.
An id is never reused, even after a rejection or a cancel.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from enum import StrEnum

from pluri_api.domain.errors import ValidationFailed
from pluri_api.domain.models import ExchangeOrder

LEDGER_CAP = 10_000
_EVICTABLE = frozenset({"PLACED", "REJECTED", "NOT_SENT"})


class LedgerState(StrEnum):
    """One client-id attempt. SENDING and UNRESOLVED are never evicted."""

    SENDING = "SENDING"
    PLACED = "PLACED"
    REJECTED = "REJECTED"
    NOT_SENT = "NOT_SENT"
    UNRESOLVED = "UNRESOLVED"


Fingerprint = tuple[str, str, str, str, str, str, bool, str]


@dataclass
class LedgerEntry:
    """One placement attempt for (account_ref, client_order_id)."""

    fingerprint: Fingerprint
    state: LedgerState
    order: ExchangeOrder | None = None
    conclusive_after_ms: int | None = None
    expires_after_ms: int | None = None


class PlacementLedger:
    """Bounded map of placement attempts. Oldest finished entries leave first."""

    def __init__(self, cap: int = LEDGER_CAP) -> None:
        if isinstance(cap, bool) or not isinstance(cap, int) or cap <= 0:
            raise ValidationFailed("placement ledger cap must be a positive whole number")
        self._cap = cap
        self._entries: OrderedDict[tuple[str, str], LedgerEntry] = OrderedDict()

    def get(self, account_ref: str, client_order_id: str) -> LedgerEntry | None:
        return self._entries.get((account_ref, client_order_id))

    def has_unresolved(self, account_ref: str) -> bool:
        """True when this account still has a SENDING or UNRESOLVED placement."""
        open_states = {LedgerState.SENDING, LedgerState.UNRESOLVED}
        return any(
            key[0] == account_ref and entry.state in open_states
            for key, entry in self._entries.items()
        )

    def reserve(
        self, account_ref: str, client_order_id: str, fingerprint: Fingerprint
    ) -> LedgerEntry:
        key = (account_ref, client_order_id)
        if key in self._entries:
            raise ValidationFailed("client order id was already used")
        self._evict_if_needed()
        entry = LedgerEntry(fingerprint=fingerprint, state=LedgerState.SENDING)
        self._entries[key] = entry
        return entry

    def __len__(self) -> int:
        return len(self._entries)

    def _evict_if_needed(self) -> None:
        while len(self._entries) >= self._cap:
            victim: tuple[str, str] | None = None
            for key, entry in self._entries.items():
                if entry.state.value in _EVICTABLE:
                    victim = key
                    break
            if victim is None:
                raise ValidationFailed("placement ledger is full")
            del self._entries[victim]
