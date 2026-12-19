"""Per-run leg cap and rate-limit stop."""

from uuid import UUID

from tests.engine.executor_support import USER, FakeClock, pending_exec_leg, store_action
from tests.engine.recovery_support import (
    READY,
    LookupProvider,
    ScriptedLookup,
    make_job,
    seed_unclear,
)

from pluri_api.domain.errors import RateLimited
from pluri_api.engine.models import AdapterUnclear, AttemptStarted
from pluri_api.engine.recovery import RecoveryConfig, RecoveryResult

REQUEST = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")


async def test_max_legs_per_run_defers_the_newest(engine_store) -> None:
    repo = engine_store.repo
    legs = []
    for index in range(21):
        leg_id = UUID(int=index + 1)
        request_id = UUID(int=1000 + index)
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
                not_before_lookup_ms=1_000 + index,
                claim_id=f"c{index}",
            ),
            1,
        )
        await repo.apply_event(
            leg_id,
            AdapterUnclear(sequence=2, attempt_no=1, conclusive_after_ms=2_000),
            1,
        )
        legs.append(leg_id)
    adapter = ScriptedLookup(result=None)
    report = await make_job(
        repo,
        LookupProvider(adapter),
        clock=FakeClock(READY),
        config=RecoveryConfig(max_concurrency=1),
    ).run_once()
    by_id = {item.leg_id: item.result for item in report.legs}
    deferred = [
        leg_id
        for leg_id, result in by_id.items()
        if result is RecoveryResult.DEFERRED_LIMIT
    ]
    assert len(deferred) == 1
    assert deferred[0] == legs[-1]
    resolved = [
        result
        for result in by_id.values()
        if result is RecoveryResult.RESOLVED_NOT_PLACED
    ]
    assert len(resolved) == 20


async def test_one_rate_limit_stops_further_lookups(engine_store) -> None:
    repo = engine_store.repo
    first = await seed_unclear(repo)
    second_id = UUID("cccccccc-cccc-cccc-cccc-cccccccccccc")
    second_request = UUID("dddddddd-dddd-dddd-dddd-dddddddddddd")
    await store_action(
        repo,
        second_request,
        (pending_exec_leg(request_id=second_request, leg_id=second_id),),
    )
    await repo.apply_event(
        second_id,
        AttemptStarted(
            sequence=1,
            attempt_no=1,
            not_before_lookup_ms=first.attempts[-1].not_before_lookup_ms + 1,
            claim_id="claim2",
        ),
        1,
    )
    await repo.apply_event(
        second_id,
        AdapterUnclear(sequence=2, attempt_no=1, conclusive_after_ms=2_000),
        1,
    )
    adapter = ScriptedLookup(error=RateLimited("slow"))
    report = await make_job(
        repo,
        LookupProvider(adapter),
        clock=FakeClock(READY),
        config=RecoveryConfig(max_concurrency=1),
    ).run_once()
    results = [item.result for item in report.legs]
    assert results[0] is RecoveryResult.LOOKUP_FAILED
    assert results[1] is RecoveryResult.DEFERRED_RATE_LIMIT
    assert len(adapter.lookups) == 1
    assert (await repo.get_leg(USER, first.leg_id)).status.value == "UNCLEAR"
