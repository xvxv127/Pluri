"""Start-slack, session-close and fallback-label review tests."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID

from pydantic import SecretStr
from tests.engine.executor_support import (
    NOW,
    USER,
    FakeClock,
    FakeProvider,
    FakeSleeper,
    FaultRepo,
    ScriptedAdapter,
    make_executor,
    pending_exec_leg,
    plan_intent,
    store_action,
)

from pluri_api.domain.enums import ExchangeEnvironment
from pluri_api.engine.enums import AttemptState, LegStatus
from pluri_api.engine.executor import ExecutorConfig, ResultCode
from pluri_api.engine.serialization import event_from_payload
from pluri_api.exchanges.session import AdapterSession

REQUEST = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
LEG = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")


class ExitFailProvider(FakeProvider):
    """SIMULATED provider whose session close raises after the body."""

    @asynccontextmanager
    async def open(
        self, user_id: str, account_ref: str, exchange_code: str
    ) -> AsyncIterator[tuple[ScriptedAdapter, AdapterSession]]:
        self.opened.append((user_id, account_ref, exchange_code))
        adapter = self.adapters.get(account_ref, self.default)
        session = AdapterSession(
            account_ref=account_ref,
            exchange_code=exchange_code,
            environment=ExchangeEnvironment.TESTNET,
            secrets={"api_key": SecretStr("test-only-secret")},
        )
        try:
            yield adapter, session
        finally:
            raise RuntimeError("session close failed")


async def test_started_retries_within_slack_still_send(engine_store) -> None:
    clock = FakeClock(NOW)
    sleeper = FakeSleeper(clock)
    adapter = ScriptedAdapter()
    wrapped = FaultRepo(engine_store.repo)
    await store_action(wrapped, REQUEST, (pending_exec_leg(request_id=REQUEST, leg_id=LEG),))
    wrapped.busy_on_started = 2
    executor = make_executor(
        wrapped,
        FakeProvider(default=adapter),
        clock=clock,
        sleeper=sleeper,
        config=ExecutorConfig(backoff_s=(1.0, 1.0, 1.0, 2.0, 4.0, 8.0)),
    )
    report = await executor.execute_action(USER, REQUEST, {LEG: plan_intent()})
    assert sum(sleeper.calls) == 2.0
    assert clock.now_ms() == NOW + 2_000
    assert len(adapter.calls) == 1
    assert report.legs[0].result is ResultCode.SENT_RECORDED
    assert report.legs[0].leg.attempts[-1].not_before_lookup_ms == NOW + 18_000 + 5_000


async def test_started_retries_past_slack_never_call_adapter(engine_store) -> None:
    clock = FakeClock(NOW)
    sleeper = FakeSleeper(clock)
    adapter = ScriptedAdapter()
    wrapped = FaultRepo(engine_store.repo)
    await store_action(wrapped, REQUEST, (pending_exec_leg(request_id=REQUEST, leg_id=LEG),))
    wrapped.busy_on_started = 3
    executor = make_executor(
        wrapped,
        FakeProvider(default=adapter),
        clock=clock,
        sleeper=sleeper,
        config=ExecutorConfig(backoff_s=(2.0, 2.0, 2.0, 2.0, 4.0, 8.0)),
    )
    report = await executor.execute_action(USER, REQUEST, {LEG: plan_intent()})
    assert clock.now_ms() > NOW + 5_000
    assert adapter.calls == []
    assert report.legs[0].result is ResultCode.NOT_SENT_RECORDED
    assert report.legs[0].leg.status is LegStatus.FAILED_NOT_SENT
    assert report.legs[0].leg.attempts[-1].state is AttemptState.NOT_SENT
    assert report.legs[0].leg.attempts[-1].reason == "StartedTooLate"
    events = [event_from_payload(row.payload) for row in await wrapped.list_events(USER, LEG)]
    assert [type(event).__name__ for event in events] == ["AttemptStarted", "AdapterNotSent"]


async def test_session_close_error_keeps_recorded_filled_report(engine_store) -> None:
    repo = engine_store.repo
    await store_action(repo, REQUEST, (pending_exec_leg(request_id=REQUEST, leg_id=LEG),))
    adapter = ScriptedAdapter()
    executor = make_executor(repo, ExitFailProvider(default=adapter))
    report = await executor.execute_action(USER, REQUEST, {LEG: plan_intent()})
    assert report.legs[0].result is ResultCode.SENT_RECORDED
    assert report.legs[0].leg.status is LegStatus.FILLED
    assert len(adapter.calls) == 1


async def test_unexpected_error_after_recorded_outcome_keeps_filled_leg(engine_store) -> None:
    repo = engine_store.repo
    await store_action(repo, REQUEST, (pending_exec_leg(request_id=REQUEST, leg_id=LEG),))
    adapter = ScriptedAdapter()
    executor = make_executor(repo, FakeProvider(default=adapter))
    original = executor._claim_and_send

    async def boom(*args, **kwargs):
        await original(*args, **kwargs)
        raise RuntimeError("after outcome")

    executor._claim_and_send = boom  # type: ignore[method-assign]
    report = await executor.execute_action(USER, REQUEST, {LEG: plan_intent()})
    assert report.legs[0].result is ResultCode.UNEXPECTED_ERROR
    assert report.legs[0].leg.status is LegStatus.FILLED
    assert report.legs[0].error_class == "RuntimeError"


async def test_unexpected_error_before_commit_leaves_pending(engine_store) -> None:
    repo = engine_store.repo
    await store_action(repo, REQUEST, (pending_exec_leg(request_id=REQUEST, leg_id=LEG),))
    adapter = ScriptedAdapter()
    executor = make_executor(repo, FakeProvider(default=adapter))
    original = repo.get_leg
    seen = {"n": 0}

    async def flaky(user_id, leg_id):
        seen["n"] += 1
        if seen["n"] == 1:
            raise RuntimeError("before commit")
        return await original(user_id, leg_id)

    repo.get_leg = flaky  # type: ignore[method-assign]
    report = await executor.execute_action(USER, REQUEST, {LEG: plan_intent()})
    repo.get_leg = original  # type: ignore[method-assign]
    assert report.legs[0].result is ResultCode.NOT_STARTED_STORAGE
    assert report.legs[0].leg.status is LegStatus.PENDING
    assert adapter.calls == []
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.PENDING
