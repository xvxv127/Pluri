"""Test-only pause gates. Not imported by production code."""

from __future__ import annotations

import asyncio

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


class SecondCheckAdvancesClockGate:
    """TEST ONLY. The pre-send read is slow enough to miss the start slack."""

    def __init__(self, clock: object, advance_ms: int) -> None:
        self._clock = clock
        self._advance_ms = advance_ms
        self.calls = 0

    def __repr__(self) -> str:
        return "SecondCheckAdvancesClockGate()"

    async def check(self, user_id: str) -> PauseDecision:
        del user_id
        self.calls += 1
        if self.calls == 2:
            self._clock._now += self._advance_ms  # type: ignore[attr-defined]
        return PauseDecision(True, ALLOWED)


class HangGate:
    """TEST ONLY. Never returns."""

    def __repr__(self) -> str:
        return "HangGate()"

    async def check(self, user_id: str) -> PauseDecision:
        del user_id
        await asyncio.sleep(3600)
        return PauseDecision(True, ALLOWED)


class FirstAllowThenHangGate:
    """TEST ONLY. Pre-session allows, pre-send hangs."""

    def __init__(self) -> None:
        self.calls = 0

    def __repr__(self) -> str:
        return "FirstAllowThenHangGate()"

    async def check(self, user_id: str) -> PauseDecision:
        del user_id
        self.calls += 1
        if self.calls == 1:
            return PauseDecision(True, ALLOWED)
        await asyncio.sleep(3600)
        return PauseDecision(True, ALLOWED)
