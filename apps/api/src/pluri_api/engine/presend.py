"""Pre-send checks. Read-only. A failed read is never a pass."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Protocol

from pluri_api.domain.enums import OrderStatus
from pluri_api.domain.models import ExchangeOrder, Instrument, Position
from pluri_api.engine.close_plan import NO_POSITION, planned_position_side
from pluri_api.engine.models import Leg
from pluri_api.engine.specs import CancelAllSpec, CancelSpec, LegSpec, OrderSpec
from pluri_api.exchanges.session import AdapterSession

SIDE_CHANGED = "SIDE_CHANGED"
POSITION_SMALLER = "POSITION_SMALLER"
CHECK_FAILED = "CHECK_FAILED"
ALREADY_FINAL = "ALREADY_FINAL"
TARGET_NOT_FOUND = "TARGET_NOT_FOUND"
NO_OPEN_ORDERS = "NO_OPEN_ORDERS"
# Same bound as recovery's lookup timeout.
READ_TIMEOUT_S = 20
_OPEN_STATUSES = frozenset({OrderStatus.OPEN, OrderStatus.PARTIALLY_FILLED})
_FINAL_STATUSES = frozenset(
    {
        OrderStatus.FILLED,
        OrderStatus.CANCELLED,
        OrderStatus.REJECTED,
        OrderStatus.EXPIRED,
    }
)


@dataclass(frozen=True)
class PreSendResult:
    ok: bool
    reason_code: str


class PositionReader(Protocol):
    async def get_positions(self, session: AdapterSession) -> list[Position]:
        """Read current positions. This port cannot place or cancel."""


class OrderLookup(Protocol):
    async def get_order_by_client_id(
        self,
        session: AdapterSession,
        instrument: Instrument,
        client_order_id: str,
    ) -> ExchangeOrder | None:
        """Look up one order. This port cannot place or cancel."""


class OpenOrderReader(Protocol):
    async def get_open_orders(self, session: AdapterSession) -> list[ExchangeOrder]:
        """Read open orders. This port cannot place or cancel."""


class PreSendChecker(Protocol):
    async def check(
        self,
        leg: Leg,
        spec: LegSpec,
        session: AdapterSession,
        adapter: object,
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


class CancelPreSendChecker:
    """Refuse a cancel whose target is missing or already final."""

    def __init__(self, *, read_timeout_s: float = READ_TIMEOUT_S) -> None:
        self._read_timeout_s = read_timeout_s

    async def check(
        self,
        leg: Leg,
        spec: LegSpec,
        session: AdapterSession,
        adapter: object,
    ) -> PreSendResult:
        del leg
        if not isinstance(spec, CancelSpec):
            return PreSendResult(ok=False, reason_code=CHECK_FAILED)
        lookup = adapter
        try:
            found = await asyncio.wait_for(
                lookup.get_order_by_client_id(  # type: ignore[attr-defined]
                    session, spec.instrument, spec.target_order_ref
                ),
                timeout=self._read_timeout_s,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            return PreSendResult(ok=False, reason_code=CHECK_FAILED)
        if found is None:
            return PreSendResult(ok=False, reason_code=TARGET_NOT_FOUND)
        if not isinstance(found, ExchangeOrder):
            return PreSendResult(ok=False, reason_code=CHECK_FAILED)
        if found.status in _OPEN_STATUSES:
            return PreSendResult(ok=True, reason_code="")
        if found.status in _FINAL_STATUSES:
            return PreSendResult(ok=False, reason_code=ALREADY_FINAL)
        return PreSendResult(ok=False, reason_code=CHECK_FAILED)


class CancelAllPreSendChecker:
    """Refuse cancel-all when the scoped book is empty or cannot be read."""

    def __init__(self, *, read_timeout_s: float = READ_TIMEOUT_S) -> None:
        self._read_timeout_s = read_timeout_s

    async def check(
        self,
        leg: Leg,
        spec: LegSpec,
        session: AdapterSession,
        adapter: object,
    ) -> PreSendResult:
        del leg
        if not isinstance(spec, CancelAllSpec):
            return PreSendResult(ok=False, reason_code=CHECK_FAILED)
        reader = adapter
        try:
            orders = await asyncio.wait_for(
                reader.get_open_orders(session),  # type: ignore[attr-defined]
                timeout=self._read_timeout_s,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            return PreSendResult(ok=False, reason_code=CHECK_FAILED)
        if not isinstance(orders, list):
            return PreSendResult(ok=False, reason_code=CHECK_FAILED)
        scoped = _orders_in_scope(orders, spec)
        if scoped is None:
            return PreSendResult(ok=False, reason_code=CHECK_FAILED)
        if not scoped:
            return PreSendResult(ok=False, reason_code=NO_OPEN_ORDERS)
        return PreSendResult(ok=True, reason_code="")


def _orders_in_scope(
    orders: list[object], spec: CancelAllSpec
) -> list[ExchangeOrder] | None:
    scoped: list[ExchangeOrder] = []
    for item in orders:
        if not isinstance(item, ExchangeOrder):
            return None
        if spec.instrument is None:
            scoped.append(item)
            continue
        if item.instrument_symbol == spec.instrument.canonical_symbol:
            scoped.append(item)
    return scoped
