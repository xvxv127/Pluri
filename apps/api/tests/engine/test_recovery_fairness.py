"""Fair selection, unmapped cooldown, and released memory."""

from decimal import Decimal
from uuid import UUID

from tests.engine.executor_support import USER, FakeClock, pending_exec_leg, store_action
from tests.engine.recovery_support import (
    READY,
    LookupProvider,
    ScriptedLookup,
    client_id_for,
    make_job,
    make_lookup_order,
    seed_unclear,
)

from pluri_api.domain.enums import OrderStatus
from pluri_api.domain.errors import ExchangeDown
from pluri_api.domain.models import ExchangeOrder, Instrument
from pluri_api.engine.enums import LegStatus
from pluri_api.engine.models import AdapterUnclear, AttemptStarted
from pluri_api.engine.recovery import RecoveryConfig, RecoveryResult
from pluri_api.exchanges.session import AdapterSession


async def _seed_unclear_leg(repo, index: int, not_before: int):
    leg_id = UUID(int=index + 1)
    request_id = UUID(int=2000 + index)
    await store_action(
        repo,
        request_id,
        (pending_exec_leg(request_id=request_id, leg_id=leg_id),),
    )
    await repo.apply_event(
        leg_id,
        AttemptStarted(
            sequence=1,
            attempt_no=1,
            not_before_lookup_ms=not_before,
            claim_id=f"c{index}",
        ),
        1,
    )
    return await repo.apply_event(
        leg_id,
        AdapterUnclear(sequence=2, attempt_no=1, conclusive_after_ms=2_000),
        1,
    )


class SelectiveLookup:
    """SIMULATED lookup. Some client ids always fail; others return a found order."""

    def __init__(
        self,
        *,
        fail_ids: set[str],
        found: dict[str, ExchangeOrder],
    ) -> None:
        self.fail_ids = fail_ids
        self.found = found
        self.lookups: list[str] = []

    async def get_order_by_client_id(
        self,
        session: AdapterSession,
        instrument: Instrument,
        client_order_id: str,
    ) -> ExchangeOrder | None:
        del session, instrument
        self.lookups.append(client_order_id)
        if client_order_id in self.fail_ids:
            raise ExchangeDown("down")
        return self.found.get(client_order_id)

    async def place_order(self, *args: object, **kwargs: object) -> ExchangeOrder:
        raise AssertionError("recovery must not send")


async def test_healthy_legs_are_not_starved_by_failing_lookups(engine_store) -> None:
    repo = engine_store.repo
    failing = []
    healthy = []
    fail_ids: set[str] = set()
    found: dict[str, ExchangeOrder] = {}
    for index in range(20):
        leg = await _seed_unclear_leg(repo, index, 1_000 + index)
        failing.append(leg)
        fail_ids.add(client_id_for(leg))
    for index in range(20, 25):
        leg = await _seed_unclear_leg(repo, index, 2_000 + index)
        healthy.append(leg)
        found[client_id_for(leg)] = make_lookup_order(
            client_order_id=client_id_for(leg),
            status=OrderStatus.OPEN,
            filled=Decimal("0"),
        )
    adapter = SelectiveLookup(fail_ids=fail_ids, found=found)
    clock = FakeClock(READY)
    job = make_job(repo, LookupProvider(adapter), clock=clock)
    for _ in range(3):
        await job.run_once()
        clock._now += 1
    for leg in healthy:
        stored = await repo.get_leg(USER, leg.leg_id)
        assert stored.status is LegStatus.OPEN
    for leg in failing:
        stored = await repo.get_leg(USER, leg.leg_id)
        assert stored.status is LegStatus.UNCLEAR


async def test_unmapped_leg_cools_down_then_is_looked_up_again(engine_store) -> None:
    repo = engine_store.repo
    stored = await seed_unclear(repo)
    adapter = ScriptedLookup(
        result=make_lookup_order(
            client_order_id=client_id_for(stored),
            status=OrderStatus.UNKNOWN,
            filled=Decimal("0.4"),
        )
    )
    clock = FakeClock(READY)
    job = make_job(repo, LookupProvider(adapter), clock=clock)
    first = await job.run_once()
    assert first.legs[0].result is RecoveryResult.FOUND_UNMAPPED
    assert len(adapter.lookups) == 1
    second = await job.run_once()
    assert second.legs[0].result is RecoveryResult.COOLDOWN
    assert len(adapter.lookups) == 1
    clock._now += 300_000
    third = await job.run_once()
    assert third.legs[0].result is RecoveryResult.FOUND_UNMAPPED
    assert len(adapter.lookups) == 2


async def test_two_runs_with_limit_two_visit_all_four_legs(engine_store) -> None:
    repo = engine_store.repo
    legs = [await _seed_unclear_leg(repo, index, 1_000 + index) for index in range(4)]
    adapter = ScriptedLookup(error=ExchangeDown("down"))
    job = make_job(
        repo,
        LookupProvider(adapter),
        clock=FakeClock(READY),
        config=RecoveryConfig(max_legs_per_run=2, max_concurrency=1),
    )
    await job.run_once()
    first = set(adapter.lookups)
    await job.run_once()
    visited = set(adapter.lookups)
    assert first == {client_id_for(legs[0]), client_id_for(legs[1])}
    assert visited == {client_id_for(leg) for leg in legs}


async def test_resolved_leg_memory_is_released(engine_store) -> None:
    repo = engine_store.repo
    stored = await seed_unclear(repo)
    adapter = ScriptedLookup(
        result=make_lookup_order(
            client_order_id=client_id_for(stored),
            status=OrderStatus.OPEN,
            filled=Decimal("0"),
        )
    )
    job = make_job(repo, LookupProvider(adapter), clock=FakeClock(READY))
    report = await job.run_once()
    assert report.legs[0].result is RecoveryResult.RESOLVED_FOUND
    assert stored.leg_id in job._last_tried_ms
    await job.run_once()
    assert stored.leg_id not in job._last_tried_ms
    assert stored.leg_id not in job._cooldown_until_ms
