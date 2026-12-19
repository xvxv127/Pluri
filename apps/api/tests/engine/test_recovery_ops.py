"""CANCEL and CANCEL_ALL recovery by reads only. SIMULATED. No sends."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from uuid import UUID

import pytest
from pydantic import SecretStr
from tests.engine.executor_support import (
    NOW,
    USER,
    FakeClock,
    FakeSleeper,
    pending_exec_leg,
    store_action,
)
from tests.engine.recovery_support import (
    AFTER_GRACE,
    CONCLUSIVE,
    NOT_BEFORE,
    READY,
    make_lookup_order,
)
from tests.engine.test_executor_cancel import TARGET, _target_order

from pluri_api.domain.enums import ExchangeEnvironment, OrderStatus, RequestType
from pluri_api.domain.errors import NotSupported, RateLimited
from pluri_api.domain.ids import derive_client_order_id
from pluri_api.engine.enums import ActorKind, LegStatus, ManualResolution
from pluri_api.engine.manual import (
    ManualResolutionCode,
    ManualResolutionConfig,
    ManualResolutionService,
)
from pluri_api.engine.models import AdapterUnclear, AttemptStarted, OperationDone
from pluri_api.engine.recovery import RecoveryConfig, RecoveryResult
from pluri_api.engine.recovery_ops import OperationRecoveryJob, OpsRecoveryResult
from pluri_api.exchanges.session import AdapterSession

REQUEST = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaa12")
LEG = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbb12")
LEG2 = UUID("cccccccc-cccc-cccc-cccc-cccccccccc12")


class ScriptedOpsRead:
    """TEST ONLY. Lookup and open-order reads. Place and cancel raise."""

    def __init__(
        self,
        found: object | None = None,
        *,
        lookup_error: BaseException | None = None,
        orders: list[object] | None = None,
        read_error: BaseException | None = None,
        on_read=None,
    ) -> None:
        self.found = found
        self.lookup_error = lookup_error
        self.orders = orders if orders is not None else []
        self.read_error = read_error
        self.on_read = on_read
        self.lookups: list[str] = []
        self.reads = 0
        self.cancel_calls = 0
        self.place_calls = 0

    async def get_order_by_client_id(self, session, instrument, client_order_id):
        del session, instrument
        self.lookups.append(client_order_id)
        if self.on_read is not None:
            await self.on_read()
        if self.lookup_error is not None:
            raise self.lookup_error
        return self.found

    async def get_open_orders(self, session):
        del session
        self.reads += 1
        if self.on_read is not None:
            await self.on_read()
        if self.read_error is not None:
            raise self.read_error
        return list(self.orders)

    async def place_order(self, *args, **kwargs):
        del args, kwargs
        self.place_calls += 1
        raise AssertionError("operation recovery must not place")

    async def cancel_order(self, *args, **kwargs):
        del args, kwargs
        self.cancel_calls += 1
        raise AssertionError("operation recovery must not cancel")

    async def cancel_all(self, *args, **kwargs):
        del args, kwargs
        self.cancel_calls += 1
        raise AssertionError("operation recovery must not cancel")


class OpsProvider:
    """SIMULATED session provider. Credentials never leave this fake."""

    def __init__(self, adapter: ScriptedOpsRead) -> None:
        self.adapter = adapter
        self.opened: list[tuple[str, str, str]] = []

    @asynccontextmanager
    async def open(
        self, user_id: str, account_ref: str, exchange_code: str
    ) -> AsyncIterator[tuple[ScriptedOpsRead, AdapterSession]]:
        self.opened.append((user_id, account_ref, exchange_code))
        session = AdapterSession(
            account_ref=account_ref,
            exchange_code=exchange_code,
            environment=ExchangeEnvironment.TESTNET,
            secrets={"api_key": SecretStr("test-only-secret")},
        )
        yield self.adapter, session


def make_ops_job(repo, adapter, *, clock=None, config=None) -> OperationRecoveryJob:
    used = clock or FakeClock(READY)
    return OperationRecoveryJob(
        repo,
        OpsProvider(adapter),
        used,
        FakeSleeper(used),
        config,
    )


async def _seed_unclear(repo, kind: RequestType, request_id=REQUEST, leg_id=LEG) -> None:
    await store_action(
        repo,
        request_id,
        (pending_exec_leg(request_id=request_id, leg_id=leg_id),),
        kind=kind,
    )
    await repo.apply_event(
        leg_id,
        AttemptStarted(
            sequence=1,
            attempt_no=1,
            not_before_lookup_ms=NOT_BEFORE,
            claim_id="claim1",
        ),
        NOW,
    )
    await repo.apply_event(
        leg_id,
        AdapterUnclear(sequence=2, attempt_no=1, conclusive_after_ms=CONCLUSIVE),
        NOW,
    )


async def _seed_sending(repo, kind: RequestType) -> None:
    await store_action(
        repo,
        REQUEST,
        (pending_exec_leg(request_id=REQUEST, leg_id=LEG),),
        kind=kind,
    )
    await repo.apply_event(
        LEG,
        AttemptStarted(
            sequence=1,
            attempt_no=1,
            not_before_lookup_ms=NOT_BEFORE,
            claim_id="claim1",
        ),
        NOW,
    )


def _manual(repo) -> ManualResolutionService:
    clock = FakeClock(READY)
    return ManualResolutionService(
        repo, clock, FakeSleeper(clock), ManualResolutionConfig()
    )


@pytest.mark.parametrize(
    ("status", "leg_status", "result"),
    [
        (OrderStatus.CANCELLED, LegStatus.DONE, OpsRecoveryResult.RESOLVED_DONE),
        (OrderStatus.FILLED, LegStatus.NOT_PLACED, OpsRecoveryResult.RESOLVED_NOT_APPLIED),
        (OrderStatus.OPEN, LegStatus.NOT_PLACED, OpsRecoveryResult.RESOLVED_NOT_APPLIED),
        (
            OrderStatus.PARTIALLY_FILLED,
            LegStatus.NOT_PLACED,
            OpsRecoveryResult.RESOLVED_NOT_APPLIED,
        ),
        (OrderStatus.REJECTED, LegStatus.NOT_PLACED, OpsRecoveryResult.RESOLVED_NOT_APPLIED),
    ],
)
async def test_cancel_recovery_maps_a_definite_lookup(
    engine_store, status, leg_status, result
) -> None:
    repo = engine_store.repo
    await _seed_unclear(repo, RequestType.CANCEL)
    filled = Decimal("1") if status is OrderStatus.FILLED else Decimal("0")
    if status is OrderStatus.PARTIALLY_FILLED:
        filled = Decimal("0.4")
    adapter = ScriptedOpsRead(
        found=make_lookup_order(
            client_order_id=TARGET,
            status=status,
            filled=filled,
        )
    )
    report = await make_ops_job(repo, adapter).run_once()
    assert report.legs[0].result is result
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is leg_status
    assert adapter.lookups == [TARGET]
    derived = derive_client_order_id(REQUEST, LEG, 1)
    assert derived not in adapter.lookups
    assert adapter.cancel_calls == 0
    assert adapter.place_calls == 0


async def test_cancel_none_or_error_leaves_unclear(engine_store) -> None:
    repo = engine_store.repo
    await _seed_unclear(repo, RequestType.CANCEL)
    adapter = ScriptedOpsRead(found=None)
    report = await make_ops_job(repo, adapter).run_once()
    assert report.legs[0].result is OpsRecoveryResult.STILL_UNCLEAR
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.UNCLEAR
    events = await repo.list_events(USER, LEG)
    assert [row.event_type for row in events] == ["AttemptStarted", "AdapterUnclear"]


async def test_cancel_lookup_error_leaves_unclear(engine_store) -> None:
    repo = engine_store.repo
    await _seed_unclear(repo, RequestType.CANCEL)
    adapter = ScriptedOpsRead(lookup_error=TimeoutError("late"))
    report = await make_ops_job(repo, adapter).run_once()
    assert report.legs[0].result is OpsRecoveryResult.LOOKUP_FAILED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.UNCLEAR


async def test_cancel_too_early_writes_nothing(engine_store) -> None:
    repo = engine_store.repo
    await _seed_unclear(repo, RequestType.CANCEL)
    before = await repo.list_events(USER, LEG)
    adapter = ScriptedOpsRead(found=_target_order(OrderStatus.CANCELLED))
    report = await make_ops_job(repo, adapter, clock=FakeClock(NOW)).run_once()
    assert report.legs[0].result is OpsRecoveryResult.TOO_EARLY
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.UNCLEAR
    assert await repo.list_events(USER, LEG) == before
    assert adapter.lookups == []


async def test_cancel_all_empty_read_is_done(engine_store) -> None:
    repo = engine_store.repo
    await _seed_unclear(repo, RequestType.CANCEL_ALL)
    adapter = ScriptedOpsRead(orders=[])
    report = await make_ops_job(repo, adapter).run_once()
    assert report.legs[0].result is OpsRecoveryResult.RESOLVED_DONE
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.DONE
    assert adapter.reads == 1
    assert adapter.lookups == []
    assert adapter.cancel_calls == 0


async def test_cancel_all_open_orders_are_not_applied(engine_store) -> None:
    repo = engine_store.repo
    await _seed_unclear(repo, RequestType.CANCEL_ALL)
    adapter = ScriptedOpsRead(orders=[_target_order(OrderStatus.OPEN)])
    report = await make_ops_job(repo, adapter).run_once()
    assert report.legs[0].result is OpsRecoveryResult.RESOLVED_NOT_APPLIED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.NOT_PLACED


async def test_cancel_all_read_error_leaves_unclear(engine_store) -> None:
    repo = engine_store.repo
    await _seed_unclear(repo, RequestType.CANCEL_ALL)
    adapter = ScriptedOpsRead(read_error=NotSupported("get_open_orders"))
    report = await make_ops_job(repo, adapter).run_once()
    assert report.legs[0].result is OpsRecoveryResult.LOOKUP_FAILED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.UNCLEAR


async def test_cancel_all_too_early_writes_nothing(engine_store) -> None:
    repo = engine_store.repo
    await _seed_unclear(repo, RequestType.CANCEL_ALL)
    before = await repo.list_events(USER, LEG)
    adapter = ScriptedOpsRead(orders=[])
    report = await make_ops_job(repo, adapter, clock=FakeClock(NOW)).run_once()
    assert report.legs[0].result is OpsRecoveryResult.TOO_EARLY
    assert await repo.list_events(USER, LEG) == before
    assert adapter.reads == 0


@pytest.mark.parametrize("kind", [RequestType.CANCEL, RequestType.CANCEL_ALL])
async def test_sending_orphan_becomes_unclear_then_resolves(engine_store, kind) -> None:
    repo = engine_store.repo
    await _seed_sending(repo, kind)
    if kind is RequestType.CANCEL:
        adapter = ScriptedOpsRead(found=_target_order(OrderStatus.CANCELLED))
    else:
        adapter = ScriptedOpsRead(orders=[])
    report = await make_ops_job(
        repo, adapter, clock=FakeClock(AFTER_GRACE)
    ).run_once()
    assert report.legs[0].result is OpsRecoveryResult.RESOLVED_DONE
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.DONE
    events = await repo.list_events(USER, LEG)
    assert [row.event_type for row in events] == [
        "AttemptStarted",
        "AdapterUnclear",
        "OperationDone",
    ]


async def test_sending_orphan_too_early_writes_nothing(engine_store) -> None:
    repo = engine_store.repo
    await _seed_sending(repo, RequestType.CANCEL)
    before = await repo.list_events(USER, LEG)
    adapter = ScriptedOpsRead(found=_target_order(OrderStatus.CANCELLED))
    report = await make_ops_job(repo, adapter, clock=FakeClock(NOW)).run_once()
    assert report.legs[0].result is OpsRecoveryResult.TOO_EARLY
    assert await repo.list_events(USER, LEG) == before
    assert adapter.lookups == []


async def test_max_legs_per_run_defers_the_newest_operation(engine_store) -> None:
    repo = engine_store.repo
    legs = []
    for index in range(21):
        leg_id = UUID(int=index + 40)
        request_id = UUID(int=2000 + index)
        await store_action(
            repo,
            request_id,
            (pending_exec_leg(request_id=request_id, leg_id=leg_id),),
            kind=RequestType.CANCEL,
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
    adapter = ScriptedOpsRead(found=None)
    report = await make_ops_job(
        repo,
        adapter,
        clock=FakeClock(READY),
        config=RecoveryConfig(max_concurrency=1),
    ).run_once()
    by_id = {item.leg_id: item.result for item in report.legs}
    deferred = [
        leg_id
        for leg_id, result in by_id.items()
        if result is OpsRecoveryResult.DEFERRED_LIMIT
    ]
    assert len(deferred) == 1
    assert deferred[0] == legs[-1]


async def test_fair_rotation_tries_the_other_leg_next(engine_store) -> None:
    repo = engine_store.repo
    await _seed_unclear(repo, RequestType.CANCEL, REQUEST, LEG)
    await _seed_unclear(repo, RequestType.CANCEL, UUID(int=11), LEG2)
    adapter = ScriptedOpsRead(found=None)
    job = make_ops_job(repo, adapter, config=RecoveryConfig(max_legs_per_run=1))
    first = await job.run_once()
    first_ids = [
        item.leg_id
        for item in first.legs
        if item.result is OpsRecoveryResult.STILL_UNCLEAR
    ]
    assert len(first_ids) == 1
    second = await job.run_once()
    second_ids = [
        item.leg_id
        for item in second.legs
        if item.result is OpsRecoveryResult.STILL_UNCLEAR
    ]
    assert len(second_ids) == 1
    assert second_ids[0] != first_ids[0]


async def test_unresolved_operation_enters_cooldown(engine_store) -> None:
    repo = engine_store.repo
    await _seed_unclear(repo, RequestType.CANCEL)
    adapter = ScriptedOpsRead(found=None)
    job = make_ops_job(repo, adapter)
    first = await job.run_once()
    assert first.legs[0].result is OpsRecoveryResult.STILL_UNCLEAR
    second = await job.run_once()
    assert second.legs[0].result is OpsRecoveryResult.COOLDOWN
    assert adapter.lookups == [TARGET]


async def test_one_rate_limit_stops_further_operation_reads(engine_store) -> None:
    repo = engine_store.repo
    await _seed_unclear(repo, RequestType.CANCEL, REQUEST, LEG)
    await _seed_unclear(repo, RequestType.CANCEL, UUID(int=9), LEG2)
    adapter = ScriptedOpsRead(lookup_error=RateLimited("slow"))
    report = await make_ops_job(
        repo, adapter, config=RecoveryConfig(max_concurrency=1)
    ).run_once()
    results = {item.result for item in report.legs}
    assert OpsRecoveryResult.LOOKUP_FAILED in results
    assert OpsRecoveryResult.DEFERRED_RATE_LIMIT in results
    assert len(adapter.lookups) == 1


async def test_concurrent_change_is_conflict(engine_store) -> None:
    repo = engine_store.repo
    await _seed_unclear(repo, RequestType.CANCEL)

    async def finish() -> None:
        await repo.apply_event(LEG, OperationDone(sequence=3, attempt_no=1), READY)

    adapter = ScriptedOpsRead(
        found=_target_order(OrderStatus.CANCELLED),
        on_read=finish,
    )
    report = await make_ops_job(repo, adapter).run_once()
    assert report.legs[0].result is OpsRecoveryResult.CONFLICT
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.DONE


async def test_finished_operation_legs_are_not_listed(engine_store) -> None:
    repo = engine_store.repo
    await _seed_unclear(repo, RequestType.CANCEL)
    await repo.apply_event(LEG, OperationDone(sequence=3, attempt_no=1), READY)
    adapter = ScriptedOpsRead(found=_target_order(OrderStatus.CANCELLED))
    report = await make_ops_job(repo, adapter).run_once()
    assert report.legs == ()
    assert adapter.lookups == []


@pytest.mark.parametrize(
    "resolution",
    [ManualResolution.OPERATION_DONE, ManualResolution.NOT_PLACED],
)
async def test_manual_resolution_still_works_after_stuck_cancel(
    engine_store, resolution
) -> None:
    repo = engine_store.repo
    await _seed_unclear(repo, RequestType.CANCEL)
    adapter = ScriptedOpsRead(found=None)
    await make_ops_job(repo, adapter).run_once()
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.UNCLEAR
    result = await _manual(repo).resolve(
        USER,
        LEG,
        resolution,
        Decimal("0"),
        None,
        "operator note",
        "op-1",
        ActorKind.OPERATOR,
    )
    assert result.code is ManualResolutionCode.RESOLVED
    final = await repo.get_leg(USER, LEG)
    if resolution is ManualResolution.OPERATION_DONE:
        assert final.status is LegStatus.DONE
    else:
        assert final.status is LegStatus.NOT_PLACED


async def test_order_recovery_still_skips_cancel_kinds(engine_store) -> None:
    from tests.engine.recovery_support import LookupProvider, ScriptedLookup, make_job

    repo = engine_store.repo
    await _seed_unclear(repo, RequestType.CANCEL)
    adapter = ScriptedLookup(result=None)
    report = await make_job(repo, LookupProvider(adapter), clock=FakeClock(READY)).run_once()
    assert report.legs[0].result is RecoveryResult.KIND_NOT_SUPPORTED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.UNCLEAR
    assert adapter.lookups == []


async def test_operation_recovery_logs_omit_ids_and_notes(engine_store, caplog) -> None:
    repo = engine_store.repo
    await _seed_unclear(repo, RequestType.CANCEL)
    adapter = ScriptedOpsRead(found=_target_order(OrderStatus.CANCELLED))
    derived = derive_client_order_id(REQUEST, LEG, 1)
    with caplog.at_level(logging.INFO):
        await make_ops_job(repo, adapter).run_once()
    text = caplog.text
    assert derived not in text
    assert TARGET not in text
    assert USER not in text
    assert "12.5" not in text
    assert "oid-1" not in text
    assert "operator note" not in text
