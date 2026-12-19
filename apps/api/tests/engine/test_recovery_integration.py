"""Crash-point recovery and executor versus recovery races."""

from decimal import Decimal

import pytest
from tests.engine.executor_support import (
    NOW,
    USER,
    CrashNow,
    FakeClock,
    FakeProvider,
    FaultRepo,
    make_executor,
    pending_exec_leg,
    plan_intent,
    store_action,
)
from tests.engine.recovery_support import (
    LEG,
    REQUEST,
    LookupOnlyAdapter,
    LookupProvider,
    fake_exchange,
    make_job,
)

from pluri_api.domain.enums import OrderStatus
from pluri_api.engine.enums import LegStatus
from pluri_api.engine.machine import fold
from pluri_api.engine.models import AdapterPlaced
from pluri_api.engine.recovery import RecoveryResult
from pluri_api.engine.serialization import event_from_payload


class CrashAfterAccept:
    """SIMULATED wrapper. Places on the fake exchange, then crashes."""

    def __init__(self, inner) -> None:
        self.inner = inner
        self.calls = 0

    async def place_order(self, session, intent):
        self.calls += 1
        await self.inner.place_order(session, intent)
        raise CrashNow()

    def __getattr__(self, name: str):
        return getattr(self.inner, name)


@pytest.mark.parametrize("point", ["b", "c", "d", "e"])
async def test_recovery_after_executor_crash_matches_exchange_truth(
    engine_store, point
) -> None:
    exchange = fake_exchange()
    if point in {"c", "d"}:
        exchange.set_price("FAKE-AAA", Decimal("100"), Decimal("0"))
        sender = CrashAfterAccept(exchange) if point == "c" else exchange
    elif point == "e":
        exchange.set_price("FAKE-AAA", Decimal("12.5"), Decimal("0"))
        sender = exchange
    else:
        sender = exchange
    wrapped = FaultRepo(engine_store.repo)
    await store_action(wrapped, REQUEST, (pending_exec_leg(request_id=REQUEST, leg_id=LEG),))
    if point == "b":
        wrapped.crash_after_started = True
    if point == "d":
        wrapped.crash_before_outcome = True
    if point == "e":
        wrapped.crash_after_outcome = True
    clock = FakeClock(NOW)
    executor = make_executor(wrapped, FakeProvider(default=sender), clock=clock)
    with pytest.raises(CrashNow):
        await executor.execute_action(USER, REQUEST, {LEG: plan_intent()})

    restarted = engine_store.restart()
    stored = await restarted.get_leg(USER, LEG)
    place_calls = getattr(sender, "calls", None)
    if place_calls is None:
        place_calls = 0 if point == "b" else 1
    clock._now = stored.attempts[-1].not_before_lookup_ms + 30_000 if stored.attempts else NOW
    lookup = LookupOnlyAdapter(exchange)
    job = make_job(restarted, LookupProvider(lookup), clock=clock)
    if point == "e":
        assert stored.status is LegStatus.FILLED
        report = await job.run_once()
        assert report.legs == ()
        assert (await restarted.get_leg(USER, LEG)).status is LegStatus.FILLED
        return

    report = await job.run_once()
    final = await restarted.get_leg(USER, LEG)
    if point == "b":
        assert report.legs[0].result is RecoveryResult.RESOLVED_NOT_PLACED
        assert final.status is LegStatus.NOT_PLACED
    else:
        assert report.legs[0].result is RecoveryResult.RESOLVED_FOUND
        assert final.status is LegStatus.OPEN
    events = [
        event_from_payload(row.payload) for row in await restarted.list_events(USER, LEG)
    ]
    assert fold(pending_exec_leg(request_id=REQUEST, leg_id=LEG), events) == final
    assert lookup.lookups >= 1
    if hasattr(sender, "calls"):
        assert sender.calls == place_calls


async def test_executor_and_recovery_race_ends_at_exchange_truth(engine_store) -> None:
    exchange = fake_exchange()
    repo = engine_store.repo
    await store_action(repo, REQUEST, (pending_exec_leg(request_id=REQUEST, leg_id=LEG),))
    clock = FakeClock(NOW)
    wrapped = FaultRepo(repo)
    wrapped.crash_before_outcome = True
    executor = make_executor(wrapped, FakeProvider(default=exchange), clock=clock)
    with pytest.raises(CrashNow):
        await executor.execute_action(USER, REQUEST, {LEG: plan_intent()})
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.SENDING
    clock._now = stored.attempts[-1].not_before_lookup_ms + 30_000
    lookup = LookupOnlyAdapter(exchange)
    job = make_job(repo, LookupProvider(lookup), clock=clock)

    async def executor_write() -> str:
        try:
            await repo.apply_event(
                LEG,
                AdapterPlaced(
                    sequence=stored.last_sequence + 1,
                    attempt_no=1,
                    order_status=OrderStatus.OPEN,
                    filled_quantity=Decimal("0"),
                    exchange_order_id="oid-exec",
                ),
                clock.now_ms(),
            )
            return "executor"
        except Exception:
            return "lost"

    import asyncio

    recovery_report, writer = await asyncio.gather(job.run_once(), executor_write())
    final = await repo.get_leg(USER, LEG)
    if final.status is LegStatus.SENDING:
        again = await job.run_once()
        final = await repo.get_leg(USER, LEG)
        assert again.legs[0].result in {
            RecoveryResult.RESOLVED_FOUND,
            RecoveryResult.CONFLICT,
        }
    assert final.status is LegStatus.OPEN
    assert recovery_report.legs[0].result in {
        RecoveryResult.RESOLVED_FOUND,
        RecoveryResult.CONFLICT,
    }
    assert writer in {"executor", "lost"}
