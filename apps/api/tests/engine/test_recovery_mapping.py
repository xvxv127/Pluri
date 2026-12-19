"""Found-order mapping for UNCLEAR and SENDING legs."""

from decimal import Decimal

import pytest
from tests.engine.executor_support import USER, FakeClock, pending_exec_leg
from tests.engine.recovery_support import (
    AFTER_GRACE,
    LEG,
    READY,
    REQUEST,
    LookupProvider,
    ScriptedLookup,
    client_id_for,
    make_job,
    make_lookup_order,
    seed_sending,
    seed_unclear,
)

from pluri_api.domain.enums import OrderStatus
from pluri_api.engine.enums import AttemptState, LegStatus
from pluri_api.engine.machine import fold
from pluri_api.engine.recovery import RecoveryResult
from pluri_api.engine.serialization import event_from_payload


async def _folded(repo, initial, leg) -> None:
    events = [
        event_from_payload(row.payload) for row in await repo.list_events(USER, leg.leg_id)
    ]
    assert fold(initial, events) == leg


@pytest.mark.parametrize("start", ["unclear", "sending"])
@pytest.mark.parametrize(
    ("status", "filled", "leg_status", "attempt_state"),
    [
        (OrderStatus.OPEN, Decimal("0"), LegStatus.OPEN, AttemptState.PLACED),
        (
            OrderStatus.PARTIALLY_FILLED,
            Decimal("0.4"),
            LegStatus.PARTIALLY_FILLED,
            AttemptState.PLACED,
        ),
        (OrderStatus.FILLED, Decimal("1"), LegStatus.FILLED, AttemptState.PLACED),
        (OrderStatus.CANCELLED, Decimal("0"), LegStatus.CANCELLED, AttemptState.PLACED),
        (OrderStatus.EXPIRED, Decimal("0.2"), LegStatus.CANCELLED, AttemptState.PLACED),
        (OrderStatus.REJECTED, Decimal("0"), LegStatus.REJECTED, AttemptState.REJECTED),
    ],
)
async def test_found_order_maps_to_the_stored_status(
    engine_store, start, status, filled, leg_status, attempt_state
) -> None:
    repo = engine_store.repo
    if start == "unclear":
        stored = await seed_unclear(repo)
        clock = FakeClock(READY)
    else:
        stored = await seed_sending(repo)
        clock = FakeClock(AFTER_GRACE)
    adapter = ScriptedLookup(
        result=make_lookup_order(
            client_order_id=client_id_for(stored), status=status, filled=filled
        )
    )
    report = await make_job(repo, LookupProvider(adapter), clock=clock).run_once()
    item = report.legs[0]
    expected = (
        RecoveryResult.RESOLVED_REFUSED
        if status is OrderStatus.REJECTED
        else RecoveryResult.RESOLVED_FOUND
    )
    assert item.result is expected
    assert len(adapter.lookups) == 1
    final = await repo.get_leg(USER, LEG)
    assert final.status is leg_status
    assert final.attempts[-1].state is attempt_state
    if status is OrderStatus.REJECTED:
        assert final.attempts[-1].reason == "RejectedOnLookup"
    await _folded(repo, pending_exec_leg(request_id=REQUEST, leg_id=LEG), final)


@pytest.mark.parametrize(
    ("status", "filled", "client", "oid"),
    [
        (OrderStatus.UNKNOWN, Decimal("0.4"), True, "oid-1"),
        (OrderStatus.REJECTED, Decimal("0.2"), True, "oid-1"),
        (OrderStatus.OPEN, Decimal("0"), False, "oid-1"),
        (OrderStatus.OPEN, Decimal("0.4"), True, "oid-1"),
        (OrderStatus.FILLED, Decimal("1"), True, None),
    ],
)
async def test_unmapped_found_order_leaves_the_leg_unchanged(
    engine_store, status, filled, client, oid
) -> None:
    repo = engine_store.repo
    stored = await seed_unclear(repo)
    order = make_lookup_order(
        client_order_id=client_id_for(stored) if client else "ffffffffffffffffffffffffffffffff",
        status=status,
        filled=filled,
        exchange_order_id=oid,
    )
    adapter = ScriptedLookup(result=order)
    report = await make_job(repo, LookupProvider(adapter), clock=FakeClock(READY)).run_once()
    assert report.legs[0].result is RecoveryResult.FOUND_UNMAPPED
    final = await repo.get_leg(USER, LEG)
    assert final == stored


@pytest.mark.parametrize("start", ["unclear", "sending"])
async def test_overfill_is_recorded_as_needs_review(engine_store, start) -> None:
    repo = engine_store.repo
    if start == "unclear":
        stored = await seed_unclear(repo)
        clock = FakeClock(READY)
    else:
        stored = await seed_sending(repo)
        clock = FakeClock(AFTER_GRACE)
    adapter = ScriptedLookup(
        result=make_lookup_order(
            client_order_id=client_id_for(stored),
            status=OrderStatus.PARTIALLY_FILLED,
            filled=Decimal("1.5"),
            quantity=Decimal("2"),
        )
    )
    report = await make_job(repo, LookupProvider(adapter), clock=clock).run_once()
    assert report.legs[0].result is RecoveryResult.NEEDS_REVIEW_RECORDED
    final = await repo.get_leg(USER, LEG)
    assert final.status is LegStatus.NEEDS_REVIEW
    events = await repo.list_events(USER, LEG)
    expected_type = "LookupFound" if start == "unclear" else "AdapterPlaced"
    assert events[-1].event_type == expected_type
    await _folded(repo, pending_exec_leg(request_id=REQUEST, leg_id=LEG), final)


async def test_status_fill_mismatch_within_quantity_stays_unmapped(engine_store) -> None:
    repo = engine_store.repo
    stored = await seed_unclear(repo)
    adapter = ScriptedLookup(
        result=make_lookup_order(
            client_order_id=client_id_for(stored),
            status=OrderStatus.OPEN,
            filled=Decimal("0.4"),
        )
    )
    report = await make_job(repo, LookupProvider(adapter), clock=FakeClock(READY)).run_once()
    assert report.legs[0].result is RecoveryResult.FOUND_UNMAPPED
    assert await repo.get_leg(USER, LEG) == stored
