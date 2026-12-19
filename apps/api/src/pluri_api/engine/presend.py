"""Pre-send checks. Read-only. A failed read is never a pass."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Protocol

from pluri_api.domain.models import Position
from pluri_api.engine.close_plan import NO_POSITION, planned_position_side
from pluri_api.engine.models import Leg
from pluri_api.engine.specs import OrderSpec
from pluri_api.exchanges.session import AdapterSession

SIDE_CHANGED = "SIDE_CHANGED"
POSITION_SMALLER = "POSITION_SMALLER"
CHECK_FAILED = "CHECK_FAILED"
# Same bound as recovery's lookup timeout.
READ_TIMEOUT_S = 20


@dataclass(frozen=True)
class PreSendResult:
    ok: bool
    reason_code: str


class PositionReader(Protocol):
    async def get_positions(self, session: AdapterSession) -> list[Position]:
        """Read current positions. This port cannot place or cancel."""


class PreSendChecker(Protocol):
    async def check(
        self,
        leg: Leg,
        spec: OrderSpec,
        session: AdapterSession,
        adapter: PositionReader,
    ) -> PreSendResult:
        """Return ok, or a short fixed reason code. Never send an order."""


class ClosePreSendChecker:
    """Refuse a close whose live position no longer matches the stored snapshot."""

    def __init__(self, *, read_timeout_s: float = READ_TIMEOUT_S) -> None:
        self._read_timeout_s = read_timeout_s

    async def check(
        self,
        leg: Leg,
        spec: OrderSpec,
        session: AdapterSession,
        adapter: PositionReader,
    ) -> PreSendResult:
        del leg
        try:
            positions = await asyncio.wait_for(
                adapter.get_positions(session),
                timeout=self._read_timeout_s,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            return PreSendResult(ok=False, reason_code=CHECK_FAILED)
        if not isinstance(positions, list):
            return PreSendResult(ok=False, reason_code=CHECK_FAILED)
        planned = planned_position_side(spec)
        matches = [
            item
            for item in positions
            if item.instrument.canonical_symbol == spec.instrument.canonical_symbol
        ]
        if not matches:
            return PreSendResult(ok=False, reason_code=NO_POSITION)
        same_side = [item for item in matches if item.side is planned]
        if not same_side:
            return PreSendResult(ok=False, reason_code=SIDE_CHANGED)
        live = same_side[0]
        if live.size < spec.quantity:
            return PreSendResult(ok=False, reason_code=POSITION_SMALLER)
        return PreSendResult(ok=True, reason_code="")
