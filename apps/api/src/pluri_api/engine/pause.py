"""Pause gate checked by the executor before every send.

The gate never raises to the executor. Unreadable or missing state is treated
as paused. Reads stay ungated so recovery and the session provider keep working.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from pluri_api.pause_store import PauseStore

UNREADABLE = "PAUSE_UNREADABLE"
ALLOWED = "ALLOWED"


@dataclass(frozen=True)
class PauseDecision:
    allowed: bool
    reason_code: str

    def __repr__(self) -> str:
        return "PauseDecision()"

    def __str__(self) -> str:
        return "PauseDecision()"


class PauseGate(Protocol):
    async def check(self, user_id: str) -> PauseDecision:
        """Return whether this user may send. Never raise to the executor."""


class StorePauseGate:
    """Reads the store on every call. No cache. Fail closed."""

    def __init__(self, store: PauseStore) -> None:
        self._store = store

    def __repr__(self) -> str:
        return "StorePauseGate()"

    async def check(self, user_id: str) -> PauseDecision:
        try:
            state = await self._store.get_state(user_id)
        except Exception:
            return PauseDecision(False, UNREADABLE)
        if state.global_paused:
            return PauseDecision(False, state.global_reason)
        if state.user_paused:
            return PauseDecision(False, state.user_reason)
        return PauseDecision(True, ALLOWED)
