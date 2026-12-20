"""Fail-closed OPEN-only guard. Postgres skips locally. SIMULATED fakes only."""

from __future__ import annotations

from decimal import Decimal
from uuid import UUID

import pytest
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
from tests.engine.recovery_support import (
    READY,
    LookupProvider,
    ScriptedLookup,
    make_job,
    make_lookup_order,
)
from tests.engine.test_resend import FakePreflight, ResendAdapter
from tests.engine.tracking_support import make_tracker
from tests.pause_support import AllowAllGate

from pluri_api.domain.enums import OrderStatus, RequestType
from pluri_api.engine.enums import LegStatus
from pluri_api.engine.executor import ResultCode
from pluri_api.engine.models import AdapterPlaced, AdapterRejected, AdapterUnclear, AttemptStarted
from pluri_api.engine.recovery import RecoveryResult
from pluri_api.engine.repository import StorageBusy
from pluri_api.engine.resend import ResendCode, ResendConfig, ResendService
from pluri_api.engine.tracking import TrackingResult

CLOSE_REQUEST = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa1")
CLOSE_LEG = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbb1")
OPEN_REQUEST = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa2")
OPEN_LEG = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbb2")


class BusyActionRepo(FaultRepo):
    """TEST ONLY. Makes the action-kind read fail."""

    async def get_action(self, user_id: str, request_id: UUID):
        del user_id, request_id
        raise StorageBusy("storage is busy")


async def _store_close(repo, request_id: UUID = CLOSE_REQUEST, leg_id: UUID = CLOSE_LEG):
    await store_action(
        repo,
        request_id,
        (pending_exec_leg(request_id=request_id, leg_id=leg_id),),
        kind=RequestType.CLOSE,
    )


async def _seed_close_unclear(repo) -> None:
    await _store_close(repo)
    await repo.apply_event(
        CLOSE_LEG,
        AttemptStarted(
            sequence=1,
            attempt_no=1,
            not_before_lookup_ms=NOW + 1_000,
            claim_id="claim1",
        ),
        NOW,
    )
    await repo.apply_event(
        CLOSE_LEG,
        AdapterUnclear(sequence=2, attempt_no=1, conclusive_after_ms=NOW + 2_000),
        NOW,
    )


async def _seed_close_open(repo) -> None:
    await _store_close(repo)
    await repo.apply_event(
        CLOSE_LEG,
        AttemptStarted(
            sequence=1,
            attempt_no=1,
            not_before_lookup_ms=NOW + 1_000,
            claim_id="claim1",
        ),
        NOW,
    )
    await repo.apply_event(
        CLOSE_LEG,
        AdapterPlaced(
            sequence=2,
            attempt_no=1,
            order_status=OrderStatus.OPEN,
            filled_quantity=Decimal("0"),
            exchange_order_id="oid-close",
        ),
        NOW,
    )


async def _seed_close_rejected(repo) -> None:
    await _store_close(repo)
    await repo.apply_event(
        CLOSE_LEG,
        AttemptStarted(
            sequence=1,
            attempt_no=1,
            not_before_lookup_ms=NOW + 1_000,
            claim_id="claim1",
        ),
        NOW,
    )
    await repo.apply_event(
        CLOSE_LEG,
        AdapterRejected(sequence=2, attempt_no=1, reason="ExchangeRejected"),
        NOW,
    )


async def _seed_open_unclear(repo) -> None:
    await store_action(
        repo,
        OPEN_REQUEST,
        (pending_exec_leg(request_id=OPEN_REQUEST, leg_id=OPEN_LEG),),
    )
    await repo.apply_event(
        OPEN_LEG,
        AttemptStarted(
            sequence=1,
            attempt_no=1,
            not_before_lookup_ms=NOW + 1_000,
            claim_id="claim2",
        ),
        NOW,
    )
    await repo.apply_event(
        OPEN_LEG,
        AdapterUnclear(sequence=2, attempt_no=1, conclusive_after_ms=NOW + 2_000),
        NOW,
    )


async def _seed_open_resting(repo) -> None:
    await store_action(
        repo,
        OPEN_REQUEST,
        (pending_exec_leg(request_id=OPEN_REQUEST, leg_id=OPEN_LEG),),
    )
    await repo.apply_event(
        OPEN_LEG,
        AttemptStarted(
            sequence=1,
            attempt_no=1,
            not_before_lookup_ms=NOW + 1_000,
            claim_id="claim2",
        ),
        NOW,
    )
    await repo.apply_event(
        OPEN_LEG,
        AdapterPlaced(
            sequence=2,
            attempt_no=1,
            order_status=OrderStatus.OPEN,
            filled_quantity=Decimal("0"),
            exchange_order_id="oid-open",
        ),
        NOW,
    )


def _started_count(events) -> int:
    return sum(1 for row in events if row.event_type == "AttemptStarted")


async def test_execute_action_refuses_a_close_action(engine_store) -> None:
    repo = engine_store.repo
    await _store_close(repo)
    adapter = ScriptedAdapter()
    provider = FakeProvider(default=adapter)
    report = await make_executor(repo, provider).execute_action(
        USER, CLOSE_REQUEST, {CLOSE_LEG: plan_intent()}
    )
    assert report.legs[0].result is ResultCode.KIND_NOT_SUPPORTED
    stored = await repo.get_leg(USER, CLOSE_LEG)
    assert stored.status is LegStatus.PENDING
    assert stored.attempts == ()
    assert _started_count(await repo.list_events(USER, CLOSE_LEG)) == 0
    assert provider.opened == []
    assert adapter.calls == []


async def test_execute_stored_action_refuses_a_close_action(engine_store) -> None:
    repo = engine_store.repo
    await _store_close(repo)
    adapter = ScriptedAdapter()
    provider = FakeProvider(default=adapter)
    report = await make_executor(repo, provider).execute_stored_action(USER, CLOSE_REQUEST)
    assert report.legs[0].result is ResultCode.KIND_NOT_SUPPORTED
    stored = await repo.get_leg(USER, CLOSE_LEG)
    assert stored.status is LegStatus.PENDING
    assert _started_count(await repo.list_events(USER, CLOSE_LEG)) == 0
    assert provider.opened == []
    assert adapter.calls == []


async def test_send_leg_refuses_a_close_action(engine_store) -> None:
    repo = engine_store.repo
    await _store_close(repo)
    adapter = ScriptedAdapter()
    provider = FakeProvider(default=adapter)
    report = await make_executor(repo, provider).send_leg(
        USER, CLOSE_LEG, {CLOSE_LEG: plan_intent()}
    )
    assert report.result is ResultCode.KIND_NOT_SUPPORTED
    stored = await repo.get_leg(USER, CLOSE_LEG)
    assert stored.status is LegStatus.PENDING
    assert _started_count(await repo.list_events(USER, CLOSE_LEG)) == 0
    assert provider.opened == []
    assert adapter.calls == []


async def test_failing_action_read_blocks_send_leg(engine_store) -> None:
    inner = engine_store.repo
    await store_action(
        inner, OPEN_REQUEST, (pending_exec_leg(request_id=OPEN_REQUEST, leg_id=OPEN_LEG),)
    )
    repo = BusyActionRepo(inner)
    adapter = ScriptedAdapter()
    provider = FakeProvider(default=adapter)
    report = await make_executor(repo, provider).send_leg(
        USER, OPEN_LEG, {OPEN_LEG: plan_intent()}
    )
    assert report.result is ResultCode.NOT_STARTED_STORAGE
    assert report.error_class == StorageBusy.__name__
    stored = await inner.get_leg(USER, OPEN_LEG)
    assert stored.status is LegStatus.PENDING
    assert _started_count(await inner.list_events(USER, OPEN_LEG)) == 0
    assert provider.opened == []
    assert adapter.calls == []


async def test_resend_refuses_a_rejected_close_leg(engine_store) -> None:
    """A failed CLOSE is never re-sent. The retry is a new close action."""
    repo = engine_store.repo
    await _seed_close_rejected(repo)
    adapter = ResendAdapter()
    provider = FakeProvider(default=adapter)
    clock = FakeClock(NOW)
    service = ResendService(
        repo,
        make_executor(repo, provider, clock=clock),
        provider,
        FakePreflight(),
        clock,
        FakeSleeper(),
        ResendConfig(),
        pause_gate=AllowAllGate(),
    )
    before = await repo.list_events(USER, CLOSE_LEG)
    result = await service.resend(USER, CLOSE_LEG)
    assert result.code is ResendCode.KIND_NOT_SUPPORTED
    assert adapter.lookup.lookups == []
    assert adapter.calls == []
    assert provider.opened == []
    assert await repo.list_events(USER, CLOSE_LEG) == before
    stored = await repo.get_leg(USER, CLOSE_LEG)
    assert stored.status is LegStatus.REJECTED


async def test_recovery_looks_up_close_and_open(engine_store) -> None:
    repo = engine_store.repo
    await _seed_close_unclear(repo)
    await _seed_open_unclear(repo)
    adapter = ScriptedLookup(result=None)
    provider = LookupProvider(adapter)
    report = await make_job(repo, provider, clock=FakeClock(READY)).run_once()
    by_id = {item.leg_id: item.result for item in report.legs}
    assert by_id[CLOSE_LEG] is RecoveryResult.RESOLVED_NOT_PLACED
    assert by_id[OPEN_LEG] is RecoveryResult.RESOLVED_NOT_PLACED
    close = await repo.get_leg(USER, CLOSE_LEG)
    assert close.status is LegStatus.NOT_PLACED
    opened = await repo.get_leg(USER, OPEN_LEG)
    assert opened.status is LegStatus.NOT_PLACED
    close_id = close.attempts[-1].client_order_id
    assert close_id in adapter.lookups
    assert len(provider.opened) == 2


async def test_tracking_tracks_close_and_open(engine_store) -> None:
    repo = engine_store.repo
    await _seed_close_open(repo)
    await _seed_open_resting(repo)
    close_leg = await repo.get_leg(USER, CLOSE_LEG)

    class MappedLookup(ScriptedLookup):
        async def get_order_by_client_id(self, session, instrument, client_order_id):
            del session, instrument
            self.lookups.append(client_order_id)
            close_id = close_leg.attempts[-1].client_order_id
            oid = "oid-close" if client_order_id == close_id else "oid-open"
            return make_lookup_order(
                client_order_id=client_order_id,
                status=OrderStatus.PARTIALLY_FILLED,
                filled=Decimal("0.4"),
                exchange_order_id=oid,
            )

    adapter = MappedLookup()
    provider = LookupProvider(adapter)
    report = await make_tracker(repo, provider).run_once()
    by_id = {item.leg_id: item.result for item in report.legs}
    assert by_id[CLOSE_LEG] is TrackingResult.FILL_RECORDED
    assert by_id[OPEN_LEG] is TrackingResult.FILL_RECORDED
    close = await repo.get_leg(USER, CLOSE_LEG)
    assert close.status is LegStatus.PARTIALLY_FILLED
    tracked = await repo.get_leg(USER, OPEN_LEG)
    assert tracked.status is LegStatus.PARTIALLY_FILLED
    assert close_leg.attempts[-1].client_order_id in adapter.lookups
    assert len(adapter.lookups) == 2
    assert len(provider.opened) == 2


@pytest.mark.parametrize(
    "kind",
    [RequestType.CANCEL, RequestType.CANCEL_ALL, RequestType.SET_LEVERAGE],
)
async def test_execute_action_refuses_a_new_operation_kind(engine_store, kind) -> None:
    repo = engine_store.repo
    await store_action(
        repo,
        CLOSE_REQUEST,
        (pending_exec_leg(request_id=CLOSE_REQUEST, leg_id=CLOSE_LEG),),
        kind=kind,
    )
    adapter = ScriptedAdapter()
    provider = FakeProvider(default=adapter)
    report = await make_executor(repo, provider).execute_action(
        USER, CLOSE_REQUEST, {CLOSE_LEG: plan_intent()}
    )
    assert report.legs[0].result is ResultCode.KIND_NOT_SUPPORTED
    stored = await repo.get_leg(USER, CLOSE_LEG)
    assert stored.status is LegStatus.PENDING
    assert stored.attempts == ()
    assert _started_count(await repo.list_events(USER, CLOSE_LEG)) == 0
    assert provider.opened == []
    assert adapter.calls == []


@pytest.mark.parametrize(
    "kind",
    [RequestType.CANCEL, RequestType.CANCEL_ALL, RequestType.SET_LEVERAGE],
)
async def test_recovery_still_skips_non_order_kinds(engine_store, kind) -> None:
    repo = engine_store.repo
    await store_action(
        repo,
        CLOSE_REQUEST,
        (pending_exec_leg(request_id=CLOSE_REQUEST, leg_id=CLOSE_LEG),),
        kind=kind,
    )
    await repo.apply_event(
        CLOSE_LEG,
        AttemptStarted(
            sequence=1,
            attempt_no=1,
            not_before_lookup_ms=NOW + 1_000,
            claim_id="claim1",
        ),
        NOW,
    )
    await repo.apply_event(
        CLOSE_LEG,
        AdapterUnclear(sequence=2, attempt_no=1, conclusive_after_ms=NOW + 2_000),
        NOW,
    )
    adapter = ScriptedLookup(result=None)
    provider = LookupProvider(adapter)
    report = await make_job(repo, provider, clock=FakeClock(READY)).run_once()
    assert report.legs[0].result is RecoveryResult.KIND_NOT_SUPPORTED
    stored = await repo.get_leg(USER, CLOSE_LEG)
    assert stored.status is LegStatus.UNCLEAR
    assert adapter.lookups == []
    assert provider.opened == []


@pytest.mark.parametrize(
    "kind",
    [RequestType.CANCEL, RequestType.CANCEL_ALL, RequestType.SET_LEVERAGE],
)
async def test_tracking_still_skips_non_order_kinds(engine_store, kind) -> None:
    repo = engine_store.repo
    await store_action(
        repo,
        CLOSE_REQUEST,
        (pending_exec_leg(request_id=CLOSE_REQUEST, leg_id=CLOSE_LEG),),
        kind=kind,
    )
    await repo.apply_event(
        CLOSE_LEG,
        AttemptStarted(
            sequence=1,
            attempt_no=1,
            not_before_lookup_ms=NOW + 1_000,
            claim_id="claim1",
        ),
        NOW,
    )
    await repo.apply_event(
        CLOSE_LEG,
        AdapterPlaced(
            sequence=2,
            attempt_no=1,
            order_status=OrderStatus.OPEN,
            filled_quantity=Decimal("0"),
            exchange_order_id="oid-op",
        ),
        NOW,
    )
    adapter = ScriptedLookup(result=None)
    provider = LookupProvider(adapter)
    report = await make_tracker(repo, provider).run_once()
    assert report.legs[0].result is TrackingResult.KIND_NOT_SUPPORTED
    stored = await repo.get_leg(USER, CLOSE_LEG)
    assert stored.status is LegStatus.OPEN
    assert adapter.lookups == []
    assert provider.opened == []


async def test_open_execute_still_sends(engine_store) -> None:
    repo = engine_store.repo
    await store_action(
        repo, OPEN_REQUEST, (pending_exec_leg(request_id=OPEN_REQUEST, leg_id=OPEN_LEG),)
    )
    adapter = ScriptedAdapter()
    report = await make_executor(repo, FakeProvider(default=adapter)).execute_action(
        USER, OPEN_REQUEST, {OPEN_LEG: plan_intent()}
    )
    assert report.legs[0].result is ResultCode.SENT_RECORDED
    assert len(adapter.calls) == 1
