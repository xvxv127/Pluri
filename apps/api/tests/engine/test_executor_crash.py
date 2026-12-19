"""Crash points. After each crash a new repository sees the last commit."""

from uuid import UUID

import pytest
from tests.engine.executor_support import (
    NOW,
    USER,
    CrashNow,
    FakeClock,
    FakeProvider,
    FaultRepo,
    ScriptedAdapter,
    make_executor,
    pending_exec_leg,
    plan_intent,
    store_action,
)

from pluri_api.engine.enums import LegStatus
from pluri_api.engine.executor import (
    START_SLACK_MS,
    UNCLEAR_MARGIN_MS,
    ExecutorConfig,
    ResultCode,
)

REQUEST = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
LEG = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")


@pytest.mark.parametrize(
    ("point", "status", "calls", "open_attempt"),
    [
        ("a", LegStatus.PENDING, 0, False),
        ("b", LegStatus.SENDING, 0, True),
        ("c", LegStatus.SENDING, 1, True),
        ("d", LegStatus.SENDING, 1, True),
        ("e", LegStatus.FILLED, 1, False),
    ],
)
async def test_crash_points_leave_a_safe_state(
    engine_store, point, status, calls, open_attempt
) -> None:
    adapter = ScriptedAdapter()
    if point == "c":
        adapter.error = CrashNow()
    wrapped = FaultRepo(engine_store.repo)
    await store_action(wrapped, REQUEST, (pending_exec_leg(request_id=REQUEST, leg_id=LEG),))
    if point == "a":
        wrapped.crash_before_started = True
    if point == "b":
        wrapped.crash_after_started = True
    if point == "d":
        wrapped.crash_before_outcome = True
    if point == "e":
        wrapped.crash_after_outcome = True
    executor = make_executor(wrapped, FakeProvider(default=adapter))
    with pytest.raises(CrashNow):
        await executor.execute_action(USER, REQUEST, {LEG: plan_intent()})

    restarted = engine_store.restart()
    stored = await restarted.get_leg(USER, LEG)
    assert stored.status is status
    assert len(adapter.calls) == calls
    open_attempts = await restarted.list_open_attempts_for_recovery()
    found = any(item.leg.leg_id == LEG for item in open_attempts)
    assert found is open_attempt

    adapter.error = None
    again = make_executor(restarted, FakeProvider(default=adapter))
    report = await again.execute_action(USER, REQUEST, {LEG: plan_intent()})
    if point == "a":
        assert report.legs[0].result is ResultCode.SENT_RECORDED
        assert len(adapter.calls) == 1
    else:
        assert len(adapter.calls) == calls
        assert report.legs[0].result is ResultCode.SKIPPED_NOT_PENDING


def _lookup_margin_delays(store_name: str) -> list[int]:
    slack = START_SLACK_MS
    if store_name == "memory":
        return list(range(slack + 1))
    thresholds = {
        0,
        slack,
        UNCLEAR_MARGIN_MS,
        int(ExecutorConfig().send_timeout_s * 1000),
    }
    sample = {0, slack}
    for threshold in thresholds:
        for delay in (threshold - 1, threshold, threshold + 1):
            if 0 <= delay <= slack:
                sample.add(delay)
    sample.update(range(0, slack + 1, 97))
    return sorted(sample)


async def test_crash_inside_adapter_keeps_lookup_after_call_plus_margin(engine_store) -> None:
    for delay in _lookup_margin_delays(engine_store.name):
        clock = FakeClock(NOW)
        adapter = ScriptedAdapter(error=CrashNow(), clock=clock)
        wrapped = FaultRepo(engine_store.repo)
        wrapped.clock = clock
        wrapped.advance_clock_after_started_ms = delay
        request_id = UUID(int=delay + 1)
        leg_id = UUID(int=delay + 10_000)
        await store_action(
            wrapped, request_id, (pending_exec_leg(request_id=request_id, leg_id=leg_id),)
        )
        executor = make_executor(wrapped, FakeProvider(default=adapter), clock=clock)
        with pytest.raises(CrashNow):
            await executor.execute_action(USER, request_id, {leg_id: plan_intent()})
        stored = await wrapped.get_leg(USER, leg_id)
        assert adapter.call_times_ms
        adapter_call_ms = adapter.call_times_ms[0]
        assert stored.attempts[-1].not_before_lookup_ms >= adapter_call_ms + UNCLEAR_MARGIN_MS
        adapter.calls.clear()
        adapter.call_times_ms.clear()
        adapter.error = CrashNow()
