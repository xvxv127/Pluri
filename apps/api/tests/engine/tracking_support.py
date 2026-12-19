"""Fakes for fill-tracking tests. SIMULATED. Not a real exchange."""

from __future__ import annotations

from decimal import Decimal
from uuid import UUID

from tests.engine.executor_support import (
    NOW,
    USER,
    FakeClock,
    FakeSleeper,
    pending_exec_leg,
    store_action,
)
from tests.engine.recovery_support import LookupProvider

from pluri_api.domain.enums import OrderStatus
from pluri_api.engine.models import AdapterPlaced, AttemptStarted, Leg
from pluri_api.engine.repository import EngineRepository
from pluri_api.engine.tracking import FillTracker, TrackingConfig

REQUEST = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
LEG = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
LEG2 = UUID("cccccccc-cccc-cccc-cccc-cccccccccccc")


def make_tracker(
    repo: EngineRepository,
    provider: LookupProvider,
    *,
    clock: FakeClock | None = None,
    sleeper: FakeSleeper | None = None,
    config: TrackingConfig | None = None,
) -> FillTracker:
    used_clock = clock or FakeClock(NOW)
    return FillTracker(
        repo,
        provider,
        used_clock,
        sleeper or FakeSleeper(used_clock),
        config,
    )


async def seed_open(
    repo: EngineRepository,
    *,
    request_id: UUID = REQUEST,
    leg_id: UUID = LEG,
    user_id: str = USER,
    fill_status: OrderStatus = OrderStatus.OPEN,
    filled: Decimal | None = None,
) -> Leg:
    quantity_filled = Decimal("0") if filled is None else filled
    await store_action(
        repo,
        request_id,
        (pending_exec_leg(request_id=request_id, leg_id=leg_id),),
        user_id=user_id,
    )
    await repo.apply_event(
        leg_id,
        AttemptStarted(
            sequence=1,
            attempt_no=1,
            not_before_lookup_ms=NOW + 1_000,
            claim_id="claim1",
        ),
        NOW,
    )
    return await repo.apply_event(
        leg_id,
        AdapterPlaced(
            sequence=2,
            attempt_no=1,
            order_status=fill_status,
            filled_quantity=quantity_filled,
            exchange_order_id="oid-1",
        ),
        NOW,
    )
