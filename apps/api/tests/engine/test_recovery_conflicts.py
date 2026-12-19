"""Concurrent writers and two recovery jobs."""

import asyncio

from tests.engine.executor_support import USER, FakeClock
from tests.engine.recovery_support import (
    LEG,
    READY,
    LookupProvider,
    ScriptedLookup,
    client_id_for,
    make_job,
    make_lookup_order,
    seed_unclear,
)

from pluri_api.domain.enums import OrderStatus
from pluri_api.engine.enums import LegStatus
from pluri_api.engine.models import LookupFound
from pluri_api.engine.recovery import RecoveryResult


async def test_other_writer_between_lookup_and_write_is_conflict(engine_store) -> None:
    repo = engine_store.repo
    stored = await seed_unclear(repo)
    order = make_lookup_order(
        client_order_id=client_id_for(stored),
        status=OrderStatus.OPEN,
        filled=stored.filled_quantity,
    )

    class RacingLookup(ScriptedLookup):
        async def get_order_by_client_id(self, session, instrument, client_order_id):
            found = await super().get_order_by_client_id(session, instrument, client_order_id)
            await repo.apply_event(
                LEG,
                LookupFound(
                    sequence=3,
                    attempt_no=1,
                    order_status=OrderStatus.FILLED,
                    filled_quantity=stored.quantity,
                    exchange_order_id="oid-other",
                ),
                READY,
            )
            return found

    adapter = RacingLookup(result=order)
    report = await make_job(repo, LookupProvider(adapter), clock=FakeClock(READY)).run_once()
    assert report.legs[0].result is RecoveryResult.CONFLICT
    final = await repo.get_leg(USER, LEG)
    assert final.status is LegStatus.FILLED
    events = await repo.list_events(USER, LEG)
    sequences = [row.sequence for row in events]
    assert sequences == list(range(1, len(sequences) + 1))


async def test_two_jobs_resolve_each_leg_once(engine_store) -> None:
    repo = engine_store.repo
    stored = await seed_unclear(repo)
    adapter = ScriptedLookup(
        result=make_lookup_order(
            client_order_id=client_id_for(stored),
            status=OrderStatus.OPEN,
            filled=stored.filled_quantity,
        )
    )
    job_a = make_job(repo, LookupProvider(adapter), clock=FakeClock(READY))
    job_b = make_job(repo, LookupProvider(adapter), clock=FakeClock(READY))
    first, second = await asyncio.gather(job_a.run_once(), job_b.run_once())
    results = {first.legs[0].result, second.legs[0].result}
    assert RecoveryResult.RESOLVED_FOUND in results
    assert results <= {RecoveryResult.RESOLVED_FOUND, RecoveryResult.CONFLICT}
    final = await repo.get_leg(USER, LEG)
    assert final.status is LegStatus.OPEN
    events = await repo.list_events(USER, LEG)
    assert [row.sequence for row in events] == [1, 2, 3]
