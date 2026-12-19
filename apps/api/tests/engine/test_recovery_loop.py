"""run_loop, drift guard, multi-user sessions, and log hygiene."""

import asyncio
import logging
from uuid import UUID

from tests.engine.executor_support import (
    OTHER_USER,
    USER,
    FakeClock,
    FakeSleeper,
    pending_exec_leg,
    store_action,
)
from tests.engine.recovery_support import (
    LEG2,
    READY,
    REQUEST,
    LookupProvider,
    ScriptedLookup,
    client_id_for,
    make_job,
    make_lookup_order,
    seed_unclear,
)

from pluri_api.domain.enums import OrderStatus
from pluri_api.engine.executor import ExecutorConfig
from pluri_api.engine.models import AdapterUnclear, AttemptStarted
from pluri_api.engine.recovery import RecoveryConfig, RecoveryResult
from pluri_api.engine.repository import StorageBusy


def test_grace_covers_executor_send_timeout() -> None:
    assert RecoveryConfig().grace_ms >= int(ExecutorConfig().send_timeout_s * 1000)


async def test_run_loop_stops_and_survives_listing_busy(engine_store) -> None:
    repo = engine_store.repo
    await seed_unclear(repo)
    adapter = ScriptedLookup(result=None)
    clock = FakeClock(READY)
    sleeper = FakeSleeper(clock)
    job = make_job(repo, LookupProvider(adapter), clock=clock, sleeper=sleeper)
    calls = {"n": 0}
    original = repo.list_open_attempts_for_recovery

    async def flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            raise StorageBusy("busy")
        return await original()

    repo.list_open_attempts_for_recovery = flaky  # type: ignore[method-assign]
    stop = asyncio.Event()

    class StopAfterSleeper(FakeSleeper):
        async def sleep(self, seconds: float) -> None:
            await super().sleep(seconds)
            await asyncio.sleep(0)
            if calls["n"] >= 3:
                stop.set()

    sleeper = StopAfterSleeper(clock)
    job = make_job(repo, LookupProvider(adapter), clock=clock, sleeper=sleeper)
    await job.run_loop(0, stop)
    assert calls["n"] >= 3
    assert sleeper.calls


async def test_two_users_open_the_matching_session(engine_store) -> None:
    repo = engine_store.repo
    first = await seed_unclear(repo, user_id=USER, account_ref="acct-1")
    request_b = UUID("dddddddd-dddd-dddd-dddd-dddddddddddd")
    await store_action(
        repo,
        request_b,
        (pending_exec_leg(request_id=request_b, leg_id=LEG2, account_ref="acct-2"),),
        user_id=OTHER_USER,
    )
    await repo.apply_event(
        LEG2,
        AttemptStarted(
            sequence=1, attempt_no=1, not_before_lookup_ms=1_000, claim_id="claimb"
        ),
        1,
    )
    await repo.apply_event(
        LEG2,
        AdapterUnclear(sequence=2, attempt_no=1, conclusive_after_ms=2_000),
        1,
    )

    adapter = ScriptedLookup(result=None)
    provider = LookupProvider(adapter)
    report = await make_job(repo, provider, clock=FakeClock(READY)).run_once()
    assert {item.result for item in report.legs} == {RecoveryResult.RESOLVED_NOT_PLACED}
    opened = {(item[0], item[1]) for item in provider.opened}
    assert opened == {(USER, "acct-1"), (OTHER_USER, "acct-2")}
    assert first.account_ref == "acct-1"


async def test_logs_omit_client_ids_prices_and_sizes(engine_store, caplog) -> None:
    repo = engine_store.repo
    stored = await seed_unclear(repo)
    adapter = ScriptedLookup(
        result=make_lookup_order(
            client_order_id=client_id_for(stored),
            status=OrderStatus.OPEN,
            filled=stored.filled_quantity,
        )
    )
    with caplog.at_level(logging.INFO):
        await make_job(repo, LookupProvider(adapter), clock=FakeClock(READY)).run_once()
    text = caplog.text
    assert stored.attempts[-1].client_order_id not in text
    assert "12.5" not in text
    assert "oid-1" not in text
    assert REQUEST.hex not in text
