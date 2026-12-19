"""Concurrency, fan-out, ownership, mismatch, logs and a property check."""

from __future__ import annotations

import asyncio
import logging
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from tests.engine.executor_support import (
    OTHER_USER,
    USER,
    FakeProvider,
    FaultRepo,
    ScriptedAdapter,
    make_executor,
    pending_exec_leg,
    plan_intent,
    store_action,
)
from tests.engine.postgres_db import skip_without_test_database

from pluri_api.domain.enums import OrderStatus
from pluri_api.domain.errors import ExchangeRejected
from pluri_api.domain.ids import derive_client_order_id
from pluri_api.engine.enums import ActionStatus, LegStatus
from pluri_api.engine.executor import ResultCode
from pluri_api.engine.machine import derive_action_status, fold
from pluri_api.engine.memory_repository import InMemoryEngineRepository
from pluri_api.engine.models import Action
from pluri_api.engine.repository import NotFound
from pluri_api.engine.serialization import event_from_payload

REQUEST = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
LEG = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
LEG2 = UUID("cccccccc-cccc-cccc-cccc-cccccccccccc")
LEG3 = UUID("dddddddd-dddd-dddd-dddd-dddddddddddd")
LEG4 = UUID("eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee")
OTHER_REQUEST = UUID("ffffffff-ffff-ffff-ffff-ffffffffffff")


async def test_two_executors_send_each_leg_once(engine_store) -> None:
    repo = engine_store.repo
    await store_action(repo, REQUEST, (pending_exec_leg(request_id=REQUEST, leg_id=LEG),))
    first = ScriptedAdapter()
    second = ScriptedAdapter()
    one = make_executor(repo, FakeProvider(default=first))
    two = make_executor(repo, FakeProvider(default=second))
    reports = await asyncio.gather(
        one.execute_action(USER, REQUEST, {LEG: plan_intent()}),
        two.execute_action(USER, REQUEST, {LEG: plan_intent()}),
    )
    assert len(first.calls) + len(second.calls) == 1
    codes = {reports[0].legs[0].result, reports[1].legs[0].result}
    assert ResultCode.SENT_RECORDED in codes
    assert ResultCode.CLAIMED_BY_OTHER in codes or ResultCode.SKIPPED_NOT_PENDING in codes


async def test_claim_ids_are_unique_per_send(engine_store) -> None:
    repo = engine_store.repo
    legs = (
        pending_exec_leg(request_id=REQUEST, leg_id=LEG, account_ref="acct-1"),
        pending_exec_leg(request_id=REQUEST, leg_id=LEG2, account_ref="acct-2"),
    )
    await store_action(repo, REQUEST, legs)
    adapters = {"acct-1": ScriptedAdapter(), "acct-2": ScriptedAdapter()}
    executor = make_executor(repo, FakeProvider(adapters=adapters))
    await executor.execute_action(
        USER, REQUEST, {LEG: plan_intent(), LEG2: plan_intent()}
    )
    claims = []
    for leg_id in (LEG, LEG2):
        events = await repo.list_events(USER, leg_id)
        started = event_from_payload(events[0].payload)
        claims.append(started.claim_id)
    assert claims[0] != claims[1]


async def test_fan_out_isolates_four_legs(engine_store) -> None:
    repo = engine_store.repo
    legs = (
        pending_exec_leg(request_id=REQUEST, leg_id=LEG, account_ref="slow"),
        pending_exec_leg(request_id=REQUEST, leg_id=LEG2, account_ref="boom"),
        pending_exec_leg(request_id=REQUEST, leg_id=LEG3, account_ref="reject"),
        pending_exec_leg(request_id=REQUEST, leg_id=LEG4, account_ref="fast"),
    )
    await store_action(repo, REQUEST, legs)
    gate = asyncio.Event()
    started = asyncio.Event()
    adapters = {
        "slow": ScriptedAdapter(gate=gate, started=started),
        "boom": ScriptedAdapter(error=RuntimeError("boom")),
        "reject": ScriptedAdapter(error=ExchangeRejected("no", "E1", "hidden")),
        "fast": ScriptedAdapter(),
    }
    executor = make_executor(repo, FakeProvider(adapters=adapters))
    plan = {leg.leg_id: plan_intent() for leg in legs}
    task = asyncio.create_task(executor.execute_action(USER, REQUEST, plan))
    await started.wait()
    for _ in range(50):
        fast = await repo.get_leg(USER, LEG4)
        if fast.status is LegStatus.FILLED:
            break
        await asyncio.sleep(0.01)
    assert fast.status is LegStatus.FILLED
    slow = await repo.get_leg(USER, LEG)
    assert slow.status is LegStatus.SENDING
    gate.set()
    report = await task
    by_id = {item.leg.leg_id: item for item in report.legs}
    assert by_id[LEG].result is ResultCode.SENT_RECORDED
    assert by_id[LEG2].result is ResultCode.UNCLEAR_RECORDED
    assert by_id[LEG3].result is ResultCode.REFUSED_RECORDED
    assert by_id[LEG4].result is ResultCode.SENT_RECORDED


async def test_storage_busy_on_one_outcome_does_not_block_others(engine_store) -> None:
    wrapped = FaultRepo(engine_store.repo)
    legs = (
        pending_exec_leg(request_id=REQUEST, leg_id=LEG, account_ref="acct-1"),
        pending_exec_leg(request_id=REQUEST, leg_id=LEG2, account_ref="acct-2"),
    )
    await store_action(wrapped, REQUEST, legs)
    adapters = {"acct-1": ScriptedAdapter(), "acct-2": ScriptedAdapter()}

    original = wrapped.apply_event

    async def busy_one(leg_id, event, now_ms):
        if leg_id == LEG and type(event).__name__ != "AttemptStarted":
            from pluri_api.engine.repository import StorageBusy

            raise StorageBusy("storage is busy")
        return await original(leg_id, event, now_ms)

    wrapped.apply_event = busy_one  # type: ignore[method-assign]
    executor = make_executor(wrapped, FakeProvider(adapters=adapters))
    report = await executor.execute_action(
        USER, REQUEST, {LEG: plan_intent(), LEG2: plan_intent()}
    )
    by_id = {item.leg.leg_id: item for item in report.legs}
    assert by_id[LEG].result is ResultCode.OUTCOME_NOT_RECORDED
    assert by_id[LEG2].result is ResultCode.SENT_RECORDED


async def test_cancel_still_records_returned_outcomes(engine_store) -> None:
    repo = engine_store.repo
    legs = (
        pending_exec_leg(request_id=REQUEST, leg_id=LEG, account_ref="slow"),
        pending_exec_leg(request_id=REQUEST, leg_id=LEG2, account_ref="fast"),
    )
    await store_action(repo, REQUEST, legs)
    gate = asyncio.Event()
    started = asyncio.Event()
    adapters = {
        "slow": ScriptedAdapter(gate=gate, started=started),
        "fast": ScriptedAdapter(),
    }
    executor = make_executor(repo, FakeProvider(adapters=adapters))
    task = asyncio.create_task(
        executor.execute_action(USER, REQUEST, {LEG: plan_intent(), LEG2: plan_intent()})
    )
    await started.wait()
    for _ in range(50):
        fast = await repo.get_leg(USER, LEG2)
        if fast.status is not LegStatus.PENDING and fast.status is not LegStatus.SENDING:
            break
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    recorded = await repo.get_leg(USER, LEG2)
    assert recorded.status is not LegStatus.PENDING
    slow = await repo.get_leg(USER, LEG)
    assert slow.status in {LegStatus.PENDING, LegStatus.SENDING}
    if slow.attempts:
        assert slow.status is not LegStatus.PENDING
    gate.set()
    del fast


async def test_other_user_request_is_not_found(engine_store) -> None:
    repo = engine_store.repo
    await store_action(repo, REQUEST, (pending_exec_leg(request_id=REQUEST, leg_id=LEG),))
    adapter = ScriptedAdapter()
    executor = make_executor(repo, FakeProvider(default=adapter))
    with pytest.raises(NotFound):
        await executor.execute_action(OTHER_USER, REQUEST, {LEG: plan_intent()})
    assert adapter.calls == []


async def test_plan_entry_for_another_action_is_ignored(engine_store) -> None:
    repo = engine_store.repo
    await store_action(repo, REQUEST, (pending_exec_leg(request_id=REQUEST, leg_id=LEG),))
    await store_action(
        repo,
        OTHER_REQUEST,
        (pending_exec_leg(request_id=OTHER_REQUEST, leg_id=LEG2),),
    )
    adapter = ScriptedAdapter()
    executor = make_executor(repo, FakeProvider(default=adapter))
    await executor.execute_action(
        USER, REQUEST, {LEG: plan_intent(), LEG2: plan_intent()}
    )
    other = await repo.get_leg(USER, LEG2)
    assert other.status is LegStatus.PENDING
    assert len(adapter.calls) == 1


async def test_intent_mismatch_leaves_pending(engine_store) -> None:
    repo = engine_store.repo
    await store_action(repo, REQUEST, (pending_exec_leg(request_id=REQUEST, leg_id=LEG),))
    adapter = ScriptedAdapter()
    executor = make_executor(repo, FakeProvider(default=adapter))
    report = await executor.execute_action(
        USER, REQUEST, {LEG: plan_intent(quantity=Decimal("2"))}
    )
    assert report.legs[0].result is ResultCode.INTENT_MISMATCH
    assert report.legs[0].leg.status is LegStatus.PENDING
    assert adapter.calls == []


async def test_provider_failure_leaves_pending(engine_store) -> None:
    repo = engine_store.repo
    await store_action(repo, REQUEST, (pending_exec_leg(request_id=REQUEST, leg_id=LEG),))
    adapter = ScriptedAdapter()
    executor = make_executor(repo, FakeProvider(default=adapter, fail=True))
    report = await executor.execute_action(USER, REQUEST, {LEG: plan_intent()})
    assert report.legs[0].result is ResultCode.PROVIDER_UNAVAILABLE
    assert report.legs[0].leg.status is LegStatus.PENDING
    assert adapter.calls == []


async def test_second_execute_does_not_call_adapter_again(engine_store) -> None:
    repo = engine_store.repo
    await store_action(repo, REQUEST, (pending_exec_leg(request_id=REQUEST, leg_id=LEG),))
    adapter = ScriptedAdapter()
    executor = make_executor(repo, FakeProvider(default=adapter))
    await executor.execute_action(USER, REQUEST, {LEG: plan_intent()})
    report = await executor.execute_action(USER, REQUEST, {LEG: plan_intent()})
    assert len(adapter.calls) == 1
    assert report.legs[0].result is ResultCode.SKIPPED_NOT_PENDING


async def test_logs_omit_sensitive_strings(engine_store, caplog) -> None:
    repo = engine_store.repo
    await store_action(repo, REQUEST, (pending_exec_leg(request_id=REQUEST, leg_id=LEG),))
    adapter = ScriptedAdapter()
    executor = make_executor(repo, FakeProvider(default=adapter))
    derived = derive_client_order_id(REQUEST, LEG, 1)
    with caplog.at_level(logging.INFO):
        await executor.execute_action(USER, REQUEST, {LEG: plan_intent()})
    text = caplog.text
    assert derived not in text
    assert "oid-1" not in text
    assert USER not in text
    assert "12.5" not in text
    assert str(Decimal("1")) not in text or "quantity" not in text


def _run_property(repo_factory, examples: int) -> None:
    @given(
        kinds=st.lists(
            st.sampled_from(["fill", "reject", "not_sent", "unclear"]),
            min_size=1,
            max_size=4,
        ),
        busy=st.lists(st.booleans(), min_size=1, max_size=4),
    )
    @settings(max_examples=examples, deadline=None)
    def check(kinds: list[str], busy: list[bool]) -> None:
        asyncio.run(_property_once(repo_factory, kinds, busy))

    check()


async def _property_once(repo_factory, kinds: list[str], busy: list[bool]) -> None:
    repo = repo_factory()
    request_id = uuid4()
    legs = []
    adapters: dict[str, ScriptedAdapter] = {}
    plan = {}
    for index, kind in enumerate(kinds):
        leg_id = uuid4()
        account = f"acct-{index}"
        legs.append(
            pending_exec_leg(request_id=request_id, leg_id=leg_id, account_ref=account)
        )
        if kind == "fill":
            adapters[account] = ScriptedAdapter(status=OrderStatus.FILLED)
        elif kind == "reject":
            adapters[account] = ScriptedAdapter(
                error=ExchangeRejected("no", "E1", "hidden")
            )
        elif kind == "not_sent":
            from pluri_api.domain.errors import ExchangeDown

            adapters[account] = ScriptedAdapter(error=ExchangeDown("no"))
        else:
            adapters[account] = ScriptedAdapter(error=RuntimeError("boom"))
        plan[leg_id] = plan_intent()
    await store_action(repo, request_id, tuple(legs))
    wrapped = FaultRepo(repo)
    if busy and busy[0]:
        wrapped.busy_on_started = 1
    executor = make_executor(wrapped, FakeProvider(adapters=adapters))
    report = await executor.execute_action(USER, request_id, plan)
    calls = []
    for adapter in adapters.values():
        calls.extend(intent.client_order_id for intent in adapter.calls)
    assert len(calls) == len(set(calls))
    rebuilt = []
    for item, original in zip(report.legs, legs, strict=True):
        events = [
            event_from_payload(row.payload)
            for row in await wrapped.list_events(USER, original.leg_id)
        ]
        assert fold(original, events) == item.leg
        called = any(
            intent.client_order_id
            == derive_client_order_id(request_id, original.leg_id, 1)
            for adapter in adapters.values()
            for intent in adapter.calls
        )
        if called:
            assert item.leg.status is not LegStatus.PENDING
        if item.leg.status is LegStatus.FAILED_NOT_SENT:
            assert called
        if item.leg.status is LegStatus.FILLED:
            assert called
        rebuilt.append(item.leg)
    action = Action(request_id=request_id, legs=tuple(rebuilt))
    assert report.action_status is derive_action_status(action)
    assert report.action_status in set(ActionStatus)


def test_memory_executor_invariants() -> None:
    _run_property(InMemoryEngineRepository, 100)


def test_postgres_executor_invariants() -> None:
    skip_without_test_database()
    from tests.engine.executor_support import _pg_connect
    from tests.engine.postgres_db import create_migrated_database, drop_database

    from pluri_api.engine.postgres_repository import PostgresEngineRepository

    created: list[str] = []

    def factory():
        database, url = create_migrated_database()
        created.append(database)
        return PostgresEngineRepository(_pg_connect(url))

    try:
        _run_property(factory, 25)
    finally:
        for database in created:
            drop_database(database)
