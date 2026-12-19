"""Crash points. After each crash a new repository sees the last commit."""

from uuid import UUID

import pytest
from tests.engine.executor_support import (
    USER,
    CrashNow,
    FakeProvider,
    FaultRepo,
    ScriptedAdapter,
    make_executor,
    pending_exec_leg,
    plan_intent,
    store_action,
)

from pluri_api.engine.enums import LegStatus
from pluri_api.engine.executor import ResultCode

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
