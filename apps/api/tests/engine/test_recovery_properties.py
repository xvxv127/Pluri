"""Recovery invariants over crash point, exchange truth, and lookup failures."""

from decimal import Decimal
from uuid import uuid4

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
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
from tests.engine.recovery_support import LookupOnlyAdapter, LookupProvider, fake_exchange, make_job

from pluri_api.engine.enums import LegStatus
from pluri_api.engine.machine import fold
from pluri_api.engine.memory_repository import InMemoryEngineRepository
from pluri_api.engine.serialization import event_from_payload
from pluri_api.exchanges.fake import FaultKind, FaultPlan


class CrashAfterAccept:
    def __init__(self, inner) -> None:
        self.inner = inner
        self.calls = 0

    async def place_order(self, session, intent):
        self.calls += 1
        await self.inner.place_order(session, intent)
        raise CrashNow()

    def __getattr__(self, name: str):
        return getattr(self.inner, name)


async def _run_case(repo, point: str, fail_lookups: int, clock_steps: int) -> None:
    request_id = uuid4()
    leg_id = uuid4()
    exchange = fake_exchange()
    exchange.set_price("FAKE-AAA", Decimal("100"), Decimal("0"))
    if fail_lookups:
        plan = FaultPlan()
        plan.arm(
            "get_order_by_client_id",
            1,
            FaultKind.EXCHANGE_DOWN,
            times=fail_lookups,
        )
        exchange._plan = plan
    sender = exchange if point != "c" else CrashAfterAccept(exchange)
    wrapped = FaultRepo(repo)
    initial = pending_exec_leg(request_id=request_id, leg_id=leg_id)
    await store_action(wrapped, request_id, (initial,))
    if point == "b":
        wrapped.crash_after_started = True
    if point == "d":
        wrapped.crash_before_outcome = True
    clock = FakeClock(NOW)
    executor = make_executor(wrapped, FakeProvider(default=sender), clock=clock)
    with pytest.raises(CrashNow):
        await executor.execute_action(USER, request_id, {leg_id: plan_intent()})
    stored = await repo.get_leg(USER, leg_id)
    lookup = LookupOnlyAdapter(exchange)
    job = make_job(repo, LookupProvider(lookup), clock=clock)
    place_calls_before = 0 if point == "b" else 1
    for _ in range(max(clock_steps, 1) + fail_lookups + 4):
        clock._now += 10_000
        if stored.attempts:
            ready = stored.attempts[-1].not_before_lookup_ms + 30_000
            if clock._now < ready:
                clock._now = ready
        await job.run_once()
        stored = await repo.get_leg(USER, leg_id)
        account = exchange._accounts.get("acct-1")
        session_order = None
        if account is not None:
            session_order = account.orders.get(stored.attempts[-1].client_order_id)
        if stored.status is LegStatus.NOT_PLACED:
            assert session_order is None
        if stored.status in {LegStatus.OPEN, LegStatus.FILLED, LegStatus.PARTIALLY_FILLED}:
            assert session_order is not None
        events = [
            event_from_payload(row.payload) for row in await repo.list_events(USER, leg_id)
        ]
        assert fold(initial, events) == stored
    assert stored.status not in {LegStatus.SENDING, LegStatus.UNCLEAR}
    if point == "b":
        assert stored.status is LegStatus.NOT_PLACED
    else:
        assert stored.status is LegStatus.OPEN
    del place_calls_before


@settings(
    max_examples=100,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    point=st.sampled_from(["b", "c", "d"]),
    fail_lookups=st.integers(min_value=0, max_value=2),
    clock_steps=st.integers(min_value=1, max_value=3),
)
async def test_recovery_invariants_memory(
    engine_store, point: str, fail_lookups: int, clock_steps: int
) -> None:
    if engine_store.name != "memory":
        pytest.skip("memory property examples run on the memory store")
    repo = InMemoryEngineRepository()
    await _run_case(repo, point, fail_lookups, clock_steps)


@settings(
    max_examples=25,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    point=st.sampled_from(["b", "c", "d"]),
    fail_lookups=st.integers(min_value=0, max_value=2),
    clock_steps=st.integers(min_value=1, max_value=3),
)
async def test_recovery_invariants_postgres(
    engine_store, point: str, fail_lookups: int, clock_steps: int
) -> None:
    if engine_store.name != "postgres":
        pytest.skip("postgres property examples run on the postgres store")
    await _run_case(engine_store.repo, point, fail_lookups, clock_steps)
