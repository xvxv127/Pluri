"""Test-only pause gates. Not imported by production code."""

from __future__ import annotations

from pluri_api.engine.pause import ALLOWED, PauseDecision


class AllowAllGate:
    """TEST ONLY. Lets existing executor and resend tests keep sending."""

    def __repr__(self) -> str:
        return "AllowAllGate()"

    async def check(self, user_id: str) -> PauseDecision:
        del user_id
        return PauseDecision(True, ALLOWED)


class DenyAllGate:
    """TEST ONLY. Always paused."""

    def __init__(self, reason_code: str = "PAUSED") -> None:
        self._reason_code = reason_code

    def __repr__(self) -> str:
        return "DenyAllGate()"

    async def check(self, user_id: str) -> PauseDecision:
        del user_id
        return PauseDecision(False, self._reason_code)


class RaisingGate:
    """TEST ONLY. Unreadable gate."""

    def __repr__(self) -> str:
        return "RaisingGate()"

    async def check(self, user_id: str) -> PauseDecision:
        del user_id
        raise RuntimeError("unreadable")


class FirstAllowThenDenyGate:
    """TEST ONLY. Pause pressed between the pre-session and pre-send checks."""

    def __init__(self) -> None:
        self.calls = 0

    def __repr__(self) -> str:
        return "FirstAllowThenDenyGate()"

    async def check(self, user_id: str) -> PauseDecision:
        del user_id
        self.calls += 1
        if self.calls == 1:
            return PauseDecision(True, ALLOWED)
        return PauseDecision(False, "PAUSED")
