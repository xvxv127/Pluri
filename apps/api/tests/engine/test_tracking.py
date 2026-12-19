"""Fill tracking for resting orders. Postgres skips locally. SIMULATED fakes only."""

from __future__ import annotations

import asyncio
import logging
from decimal import Decimal
from uuid import UUID

import pytest
from tests.engine.executor_support import (
    NOW,
    USER,
    FakeClock,
    FakeSleeper,
    FaultRepo,
    pending_exec_leg,
)
from tests.engine.recovery_support import (
    LookupProvider,
    ScriptedLookup,
    client_id_for,
    lookup_protocol_has_no_place_order,
    make_lookup_order,
    seed_unclear,
)
from tests.engine.tracking_support import LEG, LEG2, REQUEST, make_tracker, seed_open

from pluri_api.domain.enums import OrderStatus
from pluri_api.domain.errors import ExchangeDown, RateLimited
from pluri_api.engine.enums import ActorKind, LegStatus, ManualResolution
from pluri_api.engine.machine import derive_action_status, fold
from pluri_api.engine.models import Action, FillUpdate, LookupFound, ManualResolved
from pluri_api.engine.recovery import LookupAdapter
from pluri_api.engine.repository import StorageBusy
from pluri_api.engine.serialization import event_from_payload
from pluri_api.engine.tracking import TrackingConfig, TrackingResult


async def _folded(repo, leg) -> None:
    events = [
        event_from_payload(row.payload) for row in await repo.list_events(USER, leg.leg_id)
    ]
    initial = pending_exec_leg(request_id=leg.request_id, leg_id=leg.leg_id)
    assert fold(initial, events) == leg


def _found(leg, status: OrderStatus, filled: Decimal, oid: str = "oid-1"):
    return make_lookup_order(
        client_order_id=client_id_for(leg),
        status=status,
        filled=filled,
        exchange_order_id=oid,
    )


async def test_higher_fill_records_fill_update(engine_store) -> None:
    repo = engine_store.repo
    stored = await seed_open(repo)
    adapter = ScriptedLookup(result=_found(stored, OrderStatus.PARTIALLY_FILLED, Decimal("0.4")))
    report = await make_tracker(repo, LookupProvider(adapter)).run_once()
    assert report.legs[0].result is TrackingResult.FILL_RECORDED
    leg = await repo.get_leg(USER, LEG)
    assert leg.status is LegStatus.PARTIALLY_FILLED
    assert leg.filled_quantity == Decimal("0.4")
    await _folded(repo, leg)


async def test_same_fill_is_unchanged(engine_store) -> None:
    repo = engine_store.repo
    stored = await seed_open(repo)
    adapter = ScriptedLookup(result=_found(stored, OrderStatus.OPEN, Decimal("0")))
    report = await make_tracker(repo, LookupProvider(adapter)).run_once()
    assert report.legs[0].result is TrackingResult.UNCHANGED
    assert await repo.get_leg(USER, LEG) == stored


async def test_filled_lookup_finishes_the_leg(engine_store) -> None:
    repo = engine_store.repo
    stored = await seed_open(repo)
    adapter = ScriptedLookup(result=_found(stored, OrderStatus.FILLED, Decimal("1")))
    report = await make_tracker(repo, LookupProvider(adapter)).run_once()
    assert report.legs[0].result is TrackingResult.FILL_RECORDED
    leg = await repo.get_leg(USER, LEG)
    assert leg.status is LegStatus.FILLED
    await _folded(repo, leg)


async def test_two_step_fill_ends_filled(engine_store) -> None:
    repo = engine_store.repo
    stored = await seed_open(repo)
    clock = FakeClock(NOW)
    adapter = ScriptedLookup(
        queue=[
            _found(stored, OrderStatus.PARTIALLY_FILLED, Decimal("0.4")),
            _found(stored, OrderStatus.FILLED, Decimal("1")),
        ]
    )
    tracker = make_tracker(
        repo,
        LookupProvider(adapter),
        clock=clock,
        config=TrackingConfig(min_interval_s=10),
    )
    first = await tracker.run_once()
    assert first.legs[0].result is TrackingResult.FILL_RECORDED
    clock._now += 10_000
    second = await tracker.run_once()
    assert second.legs[0].result is TrackingResult.FILL_RECORDED
    leg = await repo.get_leg(USER, LEG)
    assert leg.status is LegStatus.FILLED
    await _folded(repo, leg)


async def test_cancelled_partial_fill_stays_a_fill(engine_store) -> None:
    repo = engine_store.repo
    stored = await seed_open(
        repo, fill_status=OrderStatus.PARTIALLY_FILLED, filled=Decimal("0.4")
    )
    adapter = ScriptedLookup(result=_found(stored, OrderStatus.CANCELLED, Decimal("0.4")))
    report = await make_tracker(repo, LookupProvider(adapter)).run_once()
    assert report.legs[0].result is TrackingResult.CANCEL_RECORDED
    leg = await repo.get_leg(USER, LEG)
    assert leg.status is LegStatus.CANCELLED
    assert leg.filled_quantity == Decimal("0.4")
    action = Action(request_id=REQUEST, legs=(leg,))
    assert derive_action_status(action).value == "COMPLETED_WITH_FAILURES"
    await _folded(repo, leg)


async def test_expired_order_is_cancelled(engine_store) -> None:
    repo = engine_store.repo
    stored = await seed_open(repo)
    adapter = ScriptedLookup(result=_found(stored, OrderStatus.EXPIRED, Decimal("0")))
    report = await make_tracker(repo, LookupProvider(adapter)).run_once()
    assert report.legs[0].result is TrackingResult.CANCEL_RECORDED
    assert (await repo.get_leg(USER, LEG)).status is LegStatus.CANCELLED


async def test_fill_decrease_goes_to_needs_review(engine_store) -> None:
    repo = engine_store.repo
    stored = await seed_open(
        repo, fill_status=OrderStatus.PARTIALLY_FILLED, filled=Decimal("0.4")
    )
    adapter = ScriptedLookup(
        result=_found(stored, OrderStatus.PARTIALLY_FILLED, Decimal("0.2"))
    )
    report = await make_tracker(repo, LookupProvider(adapter)).run_once()
    assert report.legs[0].result is TrackingResult.NEEDS_REVIEW_RECORDED
    assert (await repo.get_leg(USER, LEG)).status is LegStatus.NEEDS_REVIEW


async def test_overfill_goes_to_needs_review(engine_store) -> None:
    repo = engine_store.repo
    stored = await seed_open(repo)
    adapter = ScriptedLookup(
        result=make_lookup_order(
            client_order_id=client_id_for(stored),
            status=OrderStatus.FILLED,
            filled=Decimal("2"),
            quantity=Decimal("2"),
        )
    )
    report = await make_tracker(repo, LookupProvider(adapter)).run_once()
    assert report.legs[0].result is TrackingResult.NEEDS_REVIEW_RECORDED
    assert (await repo.get_leg(USER, LEG)).status is LegStatus.NEEDS_REVIEW


async def test_rejected_on_placed_attempt_is_unmapped(engine_store) -> None:
    repo = engine_store.repo
    stored = await seed_open(repo)
    adapter = ScriptedLookup(result=_found(stored, OrderStatus.REJECTED, Decimal("0")))
    report = await make_tracker(repo, LookupProvider(adapter)).run_once()
    assert report.legs[0].result is TrackingResult.FOUND_UNMAPPED
    assert await repo.get_leg(USER, LEG) == stored


async def test_none_is_never_cancelled(engine_store) -> None:
    repo = engine_store.repo
    stored = await seed_open(repo)
    adapter = ScriptedLookup(result=None)
    report = await make_tracker(repo, LookupProvider(adapter)).run_once()
    assert report.legs[0].result is TrackingResult.NOT_FOUND_NO_ACTION
    assert report.stale == ()
    assert await repo.get_leg(USER, LEG) == stored


async def test_stale_none_is_reported_and_not_cancelled(engine_store) -> None:
    repo = engine_store.repo
    stored = await seed_open(repo)
    clock = FakeClock(NOW)
    tracker = make_tracker(
        repo, LookupProvider(ScriptedLookup(result=None)), clock=clock
    )
    first = await tracker.run_once()
    assert first.legs[0].result is TrackingResult.NOT_FOUND_NO_ACTION
    clock._now += 86_400_000
    second = await tracker.run_once()
    assert second.legs[0].result is TrackingResult.NOT_FOUND_NO_ACTION
    assert second.stale == (LEG,)
    assert await repo.get_leg(USER, LEG) == stored


async def test_lookup_failure_writes_nothing(engine_store) -> None:
    repo = engine_store.repo
    stored = await seed_open(repo)
    adapter = ScriptedLookup(error=ExchangeDown("down"))
    report = await make_tracker(repo, LookupProvider(adapter)).run_once()
    assert report.legs[0].result is TrackingResult.LOOKUP_FAILED
    assert await repo.get_leg(USER, LEG) == stored


async def test_lookup_timeout_writes_nothing(engine_store) -> None:
    repo = engine_store.repo
    stored = await seed_open(repo)
    adapter = ScriptedLookup(hang=True)
    report = await make_tracker(
        repo,
        LookupProvider(adapter),
        config=TrackingConfig(lookup_timeout_s=0.01),
    ).run_once()
    assert report.legs[0].result is TrackingResult.LOOKUP_FAILED
    assert await repo.get_leg(USER, LEG) == stored


async def test_rate_limit_leaves_deferred_legs_unmarked(engine_store) -> None:
    repo = engine_store.repo
    first = await seed_open(repo)
    second = await seed_open(
        repo,
        request_id=UUID("dddddddd-dddd-dddd-dddd-dddddddddddd"),
        leg_id=LEG2,
    )
    third_id = UUID("eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee")
    third = await seed_open(
        repo,
        request_id=UUID("ffffffff-ffff-ffff-ffff-ffffffffffff"),
        leg_id=third_id,
    )
    clock = FakeClock(NOW)
    adapter = ScriptedLookup(error=RateLimited("slow"))
    tracker = make_tracker(
        repo,
        LookupProvider(adapter),
        clock=clock,
        config=TrackingConfig(min_interval_s=10),
    )
    run1 = await tracker.run_once()
    by_id = {item.leg_id: item.result for item in run1.legs}
    assert by_id[LEG] is TrackingResult.LOOKUP_FAILED
    assert by_id[LEG2] is TrackingResult.DEFERRED_RATE_LIMIT
    assert by_id[third_id] is TrackingResult.DEFERRED_RATE_LIMIT
    assert LEG in tracker._last_polled_ms
    assert LEG2 not in tracker._last_polled_ms
    assert third_id not in tracker._last_polled_ms
    adapter.error = None
    adapter.result = None
    run2 = await tracker.run_once()
    polled = [
        item.leg_id
        for item in run2.legs
        if item.result is TrackingResult.NOT_FOUND_NO_ACTION
    ]
    assert polled[:2] == [LEG2, third_id]
    skipped = {
        item.leg_id: item.result
        for item in run2.legs
        if item.result is TrackingResult.SKIPPED_INTERVAL
    }
    assert skipped[LEG] is TrackingResult.SKIPPED_INTERVAL
    del first, second, third


async def test_rate_limited_stops_the_run(engine_store) -> None:
    repo = engine_store.repo
    first = await seed_open(repo)
    second = await seed_open(
        repo,
        request_id=UUID("dddddddd-dddd-dddd-dddd-dddddddddddd"),
        leg_id=LEG2,
    )
    adapter = ScriptedLookup(error=RateLimited("slow"))
    report = await make_tracker(repo, LookupProvider(adapter)).run_once()
    by_id = {item.leg_id: item.result for item in report.legs}
    assert by_id[LEG] is TrackingResult.LOOKUP_FAILED
    assert by_id[LEG2] is TrackingResult.DEFERRED_RATE_LIMIT
    assert len(adapter.lookups) == 1
    assert await repo.get_leg(USER, LEG) == first
    assert await repo.get_leg(USER, LEG2) == second


async def test_provider_failure_writes_nothing(engine_store) -> None:
    repo = engine_store.repo
    stored = await seed_open(repo)
    report = await make_tracker(
        repo, LookupProvider(ScriptedLookup(result=None), fail=True)
    ).run_once()
    assert report.legs[0].result is TrackingResult.PROVIDER_UNAVAILABLE
    assert await repo.get_leg(USER, LEG) == stored


async def test_min_interval_skips_a_recent_leg(engine_store) -> None:
    repo = engine_store.repo
    stored = await seed_open(repo)
    clock = FakeClock(NOW)
    adapter = ScriptedLookup(result=_found(stored, OrderStatus.OPEN, Decimal("0")))
    tracker = make_tracker(
        repo,
        LookupProvider(adapter),
        clock=clock,
        config=TrackingConfig(min_interval_s=10),
    )
    first = await tracker.run_once()
    assert first.legs[0].result is TrackingResult.UNCHANGED
    clock._now += 5_000
    second = await tracker.run_once()
    assert second.legs[0].result is TrackingResult.SKIPPED_INTERVAL
    assert len(adapter.lookups) == 1


async def test_longest_ago_is_polled_first(engine_store) -> None:
    repo = engine_store.repo
    first = await seed_open(repo)
    second = await seed_open(
        repo,
        request_id=UUID("dddddddd-dddd-dddd-dddd-dddddddddddd"),
        leg_id=LEG2,
    )
    clock = FakeClock(NOW)
    adapter = ScriptedLookup(result=None)
    tracker = make_tracker(
        repo,
        LookupProvider(adapter),
        clock=clock,
        config=TrackingConfig(max_legs_per_run=1, min_interval_s=10),
    )
    run1 = await tracker.run_once()
    polled = [
        item.leg_id
        for item in run1.legs
        if item.result is TrackingResult.NOT_FOUND_NO_ACTION
    ]
    deferred = [item.leg_id for item in run1.legs if item.result is TrackingResult.DEFERRED_LIMIT]
    assert len(polled) == 1
    assert len(deferred) == 1
    clock._now += 10_000
    adapter.result = None
    run2 = await tracker.run_once()
    polled2 = [
        item.leg_id for item in run2.legs if item.result is TrackingResult.NOT_FOUND_NO_ACTION
    ]
    assert polled2 == deferred
    del first, second


async def test_max_legs_per_run_is_respected(engine_store) -> None:
    repo = engine_store.repo
    for index in range(3):
        await seed_open(
            repo,
            request_id=UUID(int=1000 + index),
            leg_id=UUID(int=2000 + index),
        )
    adapter = ScriptedLookup(result=None)
    report = await make_tracker(
        repo,
        LookupProvider(adapter),
        config=TrackingConfig(max_legs_per_run=2),
    ).run_once()
    results = [item.result for item in report.legs]
    assert results.count(TrackingResult.NOT_FOUND_NO_ACTION) == 2
    assert results.count(TrackingResult.DEFERRED_LIMIT) == 1
    assert len(adapter.lookups) == 2


async def test_machine_refusal_is_unmapped_not_conflict(engine_store) -> None:
    repo = engine_store.repo
    stored = await seed_open(repo)
    clock = FakeClock(NOW)
    adapter = ScriptedLookup(
        result=_found(
            stored,
            OrderStatus.PARTIALLY_FILLED,
            Decimal("0.4"),
            oid="oid-other",
        )
    )
    tracker = make_tracker(
        repo,
        LookupProvider(adapter),
        clock=clock,
        config=TrackingConfig(min_interval_s=10, unmapped_cooldown_s=300),
    )
    first = await tracker.run_once()
    assert first.legs[0].result is TrackingResult.FOUND_UNMAPPED
    assert await repo.get_leg(USER, LEG) == stored
    events = await repo.list_events(USER, LEG)
    assert [row.sequence for row in events] == [1, 2]
    clock._now += 10_000
    second = await tracker.run_once()
    assert second.legs[0].result is TrackingResult.COOLDOWN
    assert len(adapter.lookups) == 1
    clock._now += 300_000
    third = await tracker.run_once()
    assert third.legs[0].result is TrackingResult.FOUND_UNMAPPED
    assert len(adapter.lookups) == 2
    assert await repo.get_leg(USER, LEG) == stored


async def test_unmapped_cooldown_skips_the_next_run(engine_store) -> None:
    repo = engine_store.repo
    stored = await seed_open(repo)
    clock = FakeClock(NOW)
    adapter = ScriptedLookup(result=_found(stored, OrderStatus.UNKNOWN, Decimal("0")))
    tracker = make_tracker(
        repo,
        LookupProvider(adapter),
        clock=clock,
        config=TrackingConfig(min_interval_s=10),
    )
    first = await tracker.run_once()
    assert first.legs[0].result is TrackingResult.FOUND_UNMAPPED
    clock._now += 10_000
    second = await tracker.run_once()
    assert second.legs[0].result is TrackingResult.COOLDOWN
    assert len(adapter.lookups) == 1


async def test_concurrent_change_is_conflict(engine_store) -> None:
    repo = engine_store.repo
    stored = await seed_open(repo)

    class RacingLookup(ScriptedLookup):
        async def get_order_by_client_id(self, session, instrument, client_order_id):
            found = await super().get_order_by_client_id(session, instrument, client_order_id)
            await repo.apply_event(
                LEG,
                FillUpdate(
                    sequence=3,
                    attempt_no=1,
                    order_status=OrderStatus.FILLED,
                    filled_quantity=Decimal("1"),
                    exchange_order_id="oid-1",
                ),
                NOW,
            )
            return found

    adapter = RacingLookup(result=_found(stored, OrderStatus.PARTIALLY_FILLED, Decimal("0.4")))
    report = await make_tracker(repo, LookupProvider(adapter)).run_once()
    assert report.legs[0].result is TrackingResult.CONFLICT
    assert (await repo.get_leg(USER, LEG)).status is LegStatus.FILLED


async def test_storage_busy_then_success(engine_store) -> None:
    wrapped = FaultRepo(engine_store.repo)
    stored = await seed_open(wrapped)
    wrapped.busy_on_outcome = 0

    class BusyOnce(FaultRepo):
        def __init__(self, inner):
            super().__init__(inner)
            self.left = 1

        async def apply_event(self, leg_id, event, now_ms):
            if type(event).__name__ == "FillUpdate" and self.left:
                self.left -= 1
                raise StorageBusy("storage is busy")
            return await FaultRepo.apply_event(self, leg_id, event, now_ms)

    busy = BusyOnce(engine_store.repo)
    adapter = ScriptedLookup(result=_found(stored, OrderStatus.FILLED, Decimal("1")))
    sleeper = FakeSleeper()
    report = await make_tracker(busy, LookupProvider(adapter), sleeper=sleeper).run_once()
    assert report.legs[0].result is TrackingResult.FILL_RECORDED
    assert sleeper.calls[:1] == [0.2]
    assert (await engine_store.repo.get_leg(USER, LEG)).status is LegStatus.FILLED


async def test_permanent_storage_busy_is_write_failed(engine_store) -> None:
    class AlwaysBusy(FaultRepo):
        async def apply_event(self, leg_id, event, now_ms):
            if type(event).__name__ == "FillUpdate":
                raise StorageBusy("storage is busy")
            return await FaultRepo.apply_event(self, leg_id, event, now_ms)

    wrapped = AlwaysBusy(engine_store.repo)
    stored = await seed_open(wrapped)
    adapter = ScriptedLookup(result=_found(stored, OrderStatus.FILLED, Decimal("1")))
    report = await make_tracker(
        wrapped,
        LookupProvider(adapter),
        config=TrackingConfig(commit_retries=1, backoff_s=(0,)),
    ).run_once()
    assert report.legs[0].result is TrackingResult.WRITE_FAILED
    assert await wrapped.get_leg(USER, LEG) == stored


async def test_cancel_write_failure_keeps_the_partial_fill(engine_store) -> None:
    class FailCancel(FaultRepo):
        def __init__(self, inner):
            super().__init__(inner)
            self.fail_cancel = True

        async def apply_event(self, leg_id, event, now_ms):
            if self.fail_cancel and type(event).__name__ == "CancelConfirmed":
                raise StorageBusy("storage is busy")
            return await FaultRepo.apply_event(self, leg_id, event, now_ms)

    wrapped = FailCancel(engine_store.repo)
    stored = await seed_open(wrapped)
    clock = FakeClock(NOW)
    adapter = ScriptedLookup(result=_found(stored, OrderStatus.CANCELLED, Decimal("0.4")))
    tracker = make_tracker(
        wrapped,
        LookupProvider(adapter),
        clock=clock,
        config=TrackingConfig(
            min_interval_s=10, commit_retries=1, backoff_s=(0,)
        ),
    )
    first = await tracker.run_once()
    assert first.legs[0].result is TrackingResult.WRITE_FAILED
    leg = await wrapped.get_leg(USER, LEG)
    assert leg.status is LegStatus.PARTIALLY_FILLED
    assert leg.filled_quantity == Decimal("0.4")
    events = await wrapped.list_events(USER, LEG)
    sequences = [row.sequence for row in events]
    assert sequences == list(range(1, len(sequences) + 1))
    await _folded(wrapped, leg)
    wrapped.fail_cancel = False
    clock._now += 10_000
    second = await tracker.run_once()
    assert second.legs[0].result is TrackingResult.CANCEL_RECORDED
    done = await wrapped.get_leg(USER, LEG)
    assert done.status is LegStatus.CANCELLED
    assert done.filled_quantity == Decimal("0.4")
    await _folded(wrapped, done)


async def test_cancel_does_not_lose_a_started_write(engine_store) -> None:
    class SlowWrite(FaultRepo):
        def __init__(self, inner):
            super().__init__(inner)
            self.entered = asyncio.Event()
            self.release = asyncio.Event()

        async def apply_event(self, leg_id, event, now_ms):
            if type(event).__name__ == "FillUpdate":
                self.entered.set()
                await self.release.wait()
            return await FaultRepo.apply_event(self, leg_id, event, now_ms)

    wrapped = SlowWrite(engine_store.repo)
    stored = await seed_open(wrapped)
    adapter = ScriptedLookup(result=_found(stored, OrderStatus.FILLED, Decimal("1")))
    tracker = make_tracker(wrapped, LookupProvider(adapter))
    task = asyncio.create_task(tracker.run_once())
    await wrapped.entered.wait()
    task.cancel()
    wrapped.release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    for _ in range(50):
        leg = await wrapped.get_leg(USER, LEG)
        if leg.status is LegStatus.FILLED:
            break
        await asyncio.sleep(0)
    assert (await wrapped.get_leg(USER, LEG)).status is LegStatus.FILLED


async def test_finished_leg_is_not_polled(engine_store) -> None:
    repo = engine_store.repo
    unclear = await seed_unclear(repo)
    await repo.apply_event(
        LEG,
        LookupFound(
            sequence=3,
            attempt_no=1,
            order_status=OrderStatus.FILLED,
            filled_quantity=unclear.quantity,
            exchange_order_id="oid-1",
        ),
        NOW,
    )
    adapter = ScriptedLookup(result=None)
    report = await make_tracker(repo, LookupProvider(adapter)).run_once()
    assert report.legs == ()
    assert adapter.lookups == []


async def test_manually_resolved_leg_is_not_polled(engine_store) -> None:
    repo = engine_store.repo
    stored = await seed_open(repo)
    await repo.apply_event(
        LEG,
        FillUpdate(
            sequence=3,
            attempt_no=1,
            order_status=OrderStatus.FILLED,
            filled_quantity=Decimal("2"),
            exchange_order_id="oid-1",
        ),
        NOW,
    )
    reviewed = await repo.get_leg(USER, LEG)
    assert reviewed.status is LegStatus.NEEDS_REVIEW
    await repo.apply_event(
        LEG,
        ManualResolved(
            sequence=4,
            resolution=ManualResolution.FILLED,
            filled_quantity=stored.quantity,
            exchange_order_id="oid-1",
            note="checked",
            actor="op1",
            actor_kind=ActorKind.OPERATOR,
        ),
        NOW,
    )
    adapter = ScriptedLookup(result=None)
    report = await make_tracker(repo, LookupProvider(adapter)).run_once()
    assert report.legs == ()
    assert adapter.lookups == []


async def test_tracker_never_calls_place_or_cancel(engine_store) -> None:
    repo = engine_store.repo
    stored = await seed_open(repo)
    adapter = ScriptedLookup(result=_found(stored, OrderStatus.OPEN, Decimal("0")))
    await make_tracker(repo, LookupProvider(adapter)).run_once()
    assert lookup_protocol_has_no_place_order()
    assert not hasattr(LookupAdapter, "place_order")


async def test_logs_omit_client_ids_prices_and_sizes(engine_store, caplog) -> None:
    repo = engine_store.repo
    stored = await seed_open(repo)
    adapter = ScriptedLookup(result=_found(stored, OrderStatus.PARTIALLY_FILLED, Decimal("0.4")))
    with caplog.at_level(logging.INFO):
        await make_tracker(repo, LookupProvider(adapter)).run_once()
    text = caplog.text
    assert stored.attempts[-1].client_order_id not in text
    assert "12.5" not in text
    assert "oid-1" not in text
    assert "0.4" not in text
    assert str(LEG) in text
    assert TrackingResult.FILL_RECORDED.value in text
