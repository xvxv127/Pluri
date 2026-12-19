"""Storage faults around AttemptStarted and the outcome commit."""

from uuid import UUID

from tests.engine.executor_support import (
    USER,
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


async def _setup(engine_store, adapter: ScriptedAdapter | None = None):
    adapter = adapter or ScriptedAdapter()
    wrapped = FaultRepo(engine_store.repo)
    await store_action(wrapped, REQUEST, (pending_exec_leg(request_id=REQUEST, leg_id=LEG),))
    executor = make_executor(wrapped, FakeProvider(default=adapter))
    return wrapped, adapter, executor


async def test_storage_busy_on_started_then_success_sends_once(engine_store) -> None:
    wrapped, adapter, executor = await _setup(engine_store)
    wrapped.busy_on_started = 3
    report = await executor.execute_action(USER, REQUEST, {LEG: plan_intent()})
    assert report.legs[0].result is ResultCode.SENT_RECORDED
    assert len(adapter.calls) == 1


async def test_storage_busy_beyond_started_retries_never_sends(engine_store) -> None:
    wrapped, adapter, executor = await _setup(engine_store)
    wrapped.busy_on_started = 4
    report = await executor.execute_action(USER, REQUEST, {LEG: plan_intent()})
    assert report.legs[0].result is ResultCode.NOT_STARTED_STORAGE
    assert adapter.calls == []
    stored = await wrapped.get_leg(USER, LEG)
    assert stored.status is LegStatus.PENDING


async def test_integrity_error_on_started_never_sends(engine_store) -> None:
    wrapped, adapter, executor = await _setup(engine_store)
    wrapped.integrity_on_started = True
    report = await executor.execute_action(USER, REQUEST, {LEG: plan_intent()})
    assert report.legs[0].result is ResultCode.NOT_STARTED_STORAGE
    assert report.legs[0].error_class == "StorageIntegrityError"
    assert adapter.calls == []


async def test_storage_busy_on_outcome_then_success_records(engine_store) -> None:
    wrapped, adapter, executor = await _setup(engine_store)
    wrapped.busy_on_outcome = 2
    report = await executor.execute_action(USER, REQUEST, {LEG: plan_intent()})
    assert report.legs[0].result is ResultCode.SENT_RECORDED
    assert len(adapter.calls) == 1
    assert report.legs[0].leg.status is LegStatus.FILLED


async def test_outcome_write_failing_permanently_leaves_sending(engine_store) -> None:
    wrapped, adapter, executor = await _setup(engine_store)
    wrapped.busy_on_outcome = 20
    report = await executor.execute_action(USER, REQUEST, {LEG: plan_intent()})
    assert report.legs[0].result is ResultCode.OUTCOME_NOT_RECORDED
    assert report.legs[0].leg.status is LegStatus.SENDING
    assert len(adapter.calls) == 1
    open_attempts = await wrapped.list_open_attempts_for_recovery()
    assert any(item.leg.leg_id == LEG for item in open_attempts)


async def test_unknown_commit_on_started_retries_identical_event(engine_store) -> None:
    wrapped, adapter, executor = await _setup(engine_store)
    wrapped.busy_after_started_commit = True
    report = await executor.execute_action(USER, REQUEST, {LEG: plan_intent()})
    assert report.legs[0].result is ResultCode.SENT_RECORDED
    assert len(adapter.calls) == 1
    events = await wrapped.list_events(USER, LEG)
    started = [row for row in events if row.payload.get("type") == "AttemptStarted"]
    assert len(started) == 1
