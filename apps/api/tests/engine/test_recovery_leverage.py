"""SET_LEVERAGE recovery by reads only. SIMULATED. No sends."""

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
from tests.engine.recovery_support import AFTER_GRACE, CONCLUSIVE, NOT_BEFORE, READY
from tests.engine.test_recovery_ops import _manual

from pluri_api.domain.enums import ExchangeEnvironment, MarginMode, RequestType
from pluri_api.domain.errors import RateLimited, ValidationFailed
from pluri_api.domain.ids import derive_client_order_id
from pluri_api.domain.models import LeverageSetting
from pluri_api.engine.enums import ActorKind, LegStatus, ManualResolution
from pluri_api.engine.manual import ManualResolutionCode
from pluri_api.engine.models import AdapterUnclear, AttemptStarted, OperationDone
from pluri_api.engine.recovery import RecoveryConfig, RecoveryResult
from pluri_api.engine.recovery_ops import LeverageRead, OperationRecoveryJob, OpsRecoveryResult
from pluri_api.engine.tracking import TrackingResult
from pluri_api.exchanges.session import AdapterSession

REQUEST = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaa23")
LEG = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbb23")
LEG2 = UUID("cccccccc-cccc-cccc-cccc-cccccccccc23")

_MATCH = LeverageSetting(leverage=5, margin_mode=MarginMode.CROSS)
_OTHER = LeverageSetting(leverage=1, margin_mode=MarginMode.CROSS)


class ScriptedLeverageRead:
    """TEST ONLY. get_leverage only. set_leverage and lookups raise."""

    def __init__(
        self,
        live: object | None = None,
        *,
        read_error: BaseException | None = None,
        on_read=None,
    ) -> None:
        self.live = _MATCH if live is None else live
        self.read_error = read_error
        self.on_read = on_read
        self.reads = 0
        self.set_calls = 0
        self.lookups: list[str] = []

    async def get_leverage(self, session, instrument):
        del session, instrument
        self.reads += 1
        if self.on_read is not None:
            await self.on_read()
        if self.read_error is not None:
            raise self.read_error
        return self.live

    async def set_leverage(self, *args, **kwargs):
        del args, kwargs
        self.set_calls += 1
        raise AssertionError("operation recovery must not set leverage")

    async def get_order_by_client_id(self, session, instrument, client_order_id):
        del session, instrument
        self.lookups.append(client_order_id)
        raise AssertionError("leverage recovery must not look up a client id")

    async def place_order(self, *args, **kwargs):
        del args, kwargs
        raise AssertionError("operation recovery must not place")


class LeverageOpsProvider:
    """SIMULATED session provider. Credentials never leave this fake."""

    def __init__(self, adapter: ScriptedLeverageRead) -> None:
        self.adapter = adapter
        self.opened: list[tuple[str, str, str]] = []

    @asynccontextmanager
    async def open(
        self, user_id: str, account_ref: str, exchange_code: str
    ) -> AsyncIterator[tuple[ScriptedLeverageRead, AdapterSession]]:
        self.opened.append((user_id, account_ref, exchange_code))
        session = AdapterSession(
            account_ref=account_ref,
            exchange_code=exchange_code,
            environment=ExchangeEnvironment.TESTNET,
            secrets={"api_key": SecretStr("test-only-secret")},
        )
        yield self.adapter, session


def make_job(repo, adapter, *, clock=None, config=None) -> OperationRecoveryJob:
    used = clock or FakeClock(READY)
    return OperationRecoveryJob(
        repo,
        LeverageOpsProvider(adapter),
        used,
        FakeSleeper(used),
        config,
    )


async def _seed_unclear(repo, request_id=REQUEST, leg_id=LEG) -> None:
    await store_action(
        repo,
        request_id,
        (pending_exec_leg(request_id=request_id, leg_id=leg_id),),
        kind=RequestType.SET_LEVERAGE,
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


async def _seed_sending(repo) -> None:
    await store_action(
        repo,
        REQUEST,
        (pending_exec_leg(request_id=REQUEST, leg_id=LEG),),
        kind=RequestType.SET_LEVERAGE,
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


def test_leverage_recovery_port_can_only_read() -> None:
    assert "set_leverage" not in LeverageRead.__dict__
    assert "place_order" not in LeverageRead.__dict__
    assert "get_order_by_client_id" not in LeverageRead.__dict__


async def test_equal_leverage_read_is_done(engine_store) -> None:
    repo = engine_store.repo
    await _seed_unclear(repo)
    adapter = ScriptedLeverageRead(live=_MATCH)
    report = await make_job(repo, adapter).run_once()
    assert report.legs[0].result is OpsRecoveryResult.RESOLVED_DONE
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.DONE
    assert adapter.reads == 1
    assert adapter.set_calls == 0
    derived = derive_client_order_id(REQUEST, LEG, 1)
    assert derived not in adapter.lookups
    assert adapter.lookups == []


async def test_differing_leverage_read_is_not_applied(engine_store) -> None:
    repo = engine_store.repo
    await _seed_unclear(repo)
    adapter = ScriptedLeverageRead(live=_OTHER)
    report = await make_job(repo, adapter).run_once()
    assert report.legs[0].result is OpsRecoveryResult.RESOLVED_NOT_APPLIED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.NOT_PLACED
    assert adapter.set_calls == 0


async def test_unmapped_leverage_reply_leaves_unclear(engine_store) -> None:
    repo = engine_store.repo
    await _seed_unclear(repo)
    adapter = ScriptedLeverageRead(live="not-a-setting")
    report = await make_job(repo, adapter).run_once()
    assert report.legs[0].result is OpsRecoveryResult.STILL_UNCLEAR
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.UNCLEAR


@pytest.mark.parametrize(
    "error",
    [TimeoutError("late"), ValidationFailed("bad"), RateLimited("slow")],
)
async def test_leverage_read_error_leaves_unclear(engine_store, error) -> None:
    repo = engine_store.repo
    await _seed_unclear(repo)
    adapter = ScriptedLeverageRead(read_error=error)
    report = await make_job(repo, adapter).run_once()
    assert report.legs[0].result is OpsRecoveryResult.LOOKUP_FAILED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.UNCLEAR
    assert adapter.set_calls == 0


async def test_leverage_too_early_writes_nothing(engine_store) -> None:
    repo = engine_store.repo
    await _seed_unclear(repo)
    before = await repo.list_events(USER, LEG)
    adapter = ScriptedLeverageRead(live=_MATCH)
    report = await make_job(repo, adapter, clock=FakeClock(NOW)).run_once()
    assert report.legs[0].result is OpsRecoveryResult.TOO_EARLY
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.UNCLEAR
    assert await repo.list_events(USER, LEG) == before
    assert adapter.reads == 0


async def test_leverage_sending_orphan_becomes_unclear_then_resolves(engine_store) -> None:
    repo = engine_store.repo
    await _seed_sending(repo)
    adapter = ScriptedLeverageRead(live=_MATCH)
    report = await make_job(repo, adapter, clock=FakeClock(AFTER_GRACE)).run_once()
    assert report.legs[0].result is OpsRecoveryResult.RESOLVED_DONE
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.DONE
    events = await repo.list_events(USER, LEG)
    assert [row.event_type for row in events] == [
        "AttemptStarted",
        "AdapterUnclear",
        "OperationDone",
    ]


async def test_leverage_sending_orphan_too_early_writes_nothing(engine_store) -> None:
    repo = engine_store.repo
    await _seed_sending(repo)
    before = await repo.list_events(USER, LEG)
    adapter = ScriptedLeverageRead(live=_MATCH)
    report = await make_job(repo, adapter, clock=FakeClock(NOW)).run_once()
    assert report.legs[0].result is OpsRecoveryResult.TOO_EARLY
    assert await repo.list_events(USER, LEG) == before
    assert adapter.reads == 0


async def test_max_legs_per_run_defers_the_newest_leverage(engine_store) -> None:
    repo = engine_store.repo
    legs = []
    for index in range(21):
        leg_id = UUID(int=index + 80)
        request_id = UUID(int=3000 + index)
        await store_action(
            repo,
            request_id,
            (pending_exec_leg(request_id=request_id, leg_id=leg_id),),
            kind=RequestType.SET_LEVERAGE,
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
    adapter = ScriptedLeverageRead(live=_OTHER)
    report = await make_job(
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


async def test_fair_rotation_tries_the_other_leverage_leg_next(engine_store) -> None:
    repo = engine_store.repo
    await _seed_unclear(repo, REQUEST, LEG)
    await _seed_unclear(repo, UUID(int=21), LEG2)
    adapter = ScriptedLeverageRead(live=_OTHER)
    job = make_job(repo, adapter, config=RecoveryConfig(max_legs_per_run=1))
    first = await job.run_once()
    first_ids = [
        item.leg_id
        for item in first.legs
        if item.result is OpsRecoveryResult.RESOLVED_NOT_APPLIED
    ]
    assert len(first_ids) == 1
    second = await job.run_once()
    second_ids = [
        item.leg_id
        for item in second.legs
        if item.result is OpsRecoveryResult.RESOLVED_NOT_APPLIED
    ]
    assert len(second_ids) == 1
    assert second_ids[0] != first_ids[0]


async def test_unresolved_leverage_enters_cooldown(engine_store) -> None:
    repo = engine_store.repo
    await _seed_unclear(repo)
    adapter = ScriptedLeverageRead(live="not-a-setting")
    job = make_job(repo, adapter)
    first = await job.run_once()
    assert first.legs[0].result is OpsRecoveryResult.STILL_UNCLEAR
    second = await job.run_once()
    assert second.legs[0].result is OpsRecoveryResult.COOLDOWN
    assert adapter.reads == 1


async def test_one_rate_limit_stops_further_leverage_reads(engine_store) -> None:
    repo = engine_store.repo
    await _seed_unclear(repo, REQUEST, LEG)
    await _seed_unclear(repo, UUID(int=19), LEG2)
    adapter = ScriptedLeverageRead(read_error=RateLimited("slow"))
    report = await make_job(
        repo, adapter, config=RecoveryConfig(max_concurrency=1)
    ).run_once()
    results = {item.result for item in report.legs}
    assert OpsRecoveryResult.LOOKUP_FAILED in results
    assert OpsRecoveryResult.DEFERRED_RATE_LIMIT in results
    assert adapter.reads == 1


async def test_concurrent_leverage_change_is_conflict(engine_store) -> None:
    repo = engine_store.repo
    await _seed_unclear(repo)

    async def finish() -> None:
        await repo.apply_event(LEG, OperationDone(sequence=3, attempt_no=1), READY)

    adapter = ScriptedLeverageRead(live=_MATCH, on_read=finish)
    report = await make_job(repo, adapter).run_once()
    assert report.legs[0].result is OpsRecoveryResult.CONFLICT
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.DONE


async def test_finished_leverage_legs_are_not_listed(engine_store) -> None:
    repo = engine_store.repo
    await _seed_unclear(repo)
    await repo.apply_event(LEG, OperationDone(sequence=3, attempt_no=1), READY)
    adapter = ScriptedLeverageRead(live=_MATCH)
    report = await make_job(repo, adapter).run_once()
    assert report.legs == ()
    assert adapter.reads == 0


@pytest.mark.parametrize(
    "resolution",
    [ManualResolution.OPERATION_DONE, ManualResolution.NOT_PLACED],
)
async def test_manual_resolution_still_works_after_stuck_leverage(
    engine_store, resolution
) -> None:
    repo = engine_store.repo
    await _seed_unclear(repo)
    adapter = ScriptedLeverageRead(live="not-a-setting")
    await make_job(repo, adapter).run_once()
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


async def test_order_recovery_still_skips_set_leverage(engine_store) -> None:
    from tests.engine.recovery_support import LookupProvider, ScriptedLookup
    from tests.engine.recovery_support import make_job as make_order_job

    repo = engine_store.repo
    await _seed_unclear(repo)
    adapter = ScriptedLookup(result=None)
    report = await make_order_job(
        repo, LookupProvider(adapter), clock=FakeClock(READY)
    ).run_once()
    assert report.legs[0].result is RecoveryResult.KIND_NOT_SUPPORTED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.UNCLEAR
    assert adapter.lookups == []


async def test_fill_tracker_still_skips_set_leverage(engine_store) -> None:
    from tests.engine.recovery_support import LookupProvider, ScriptedLookup
    from tests.engine.tracking_support import make_tracker

    repo = engine_store.repo
    await store_action(
        repo,
        REQUEST,
        (pending_exec_leg(request_id=REQUEST, leg_id=LEG),),
        kind=RequestType.SET_LEVERAGE,
    )
    await repo.apply_event(
        LEG,
        AttemptStarted(
            sequence=1,
            attempt_no=1,
            not_before_lookup_ms=NOW + 1_000,
            claim_id="claim1",
        ),
        NOW,
    )
    from pluri_api.domain.enums import OrderStatus
    from pluri_api.engine.models import AdapterPlaced

    await repo.apply_event(
        LEG,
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
    report = await make_tracker(repo, LookupProvider(adapter)).run_once()
    assert report.legs[0].result is TrackingResult.KIND_NOT_SUPPORTED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.OPEN
    assert adapter.lookups == []


async def test_leverage_recovery_logs_omit_values_and_ids(engine_store, caplog) -> None:
    repo = engine_store.repo
    await _seed_unclear(repo)
    adapter = ScriptedLeverageRead(live=_MATCH)
    derived = derive_client_order_id(REQUEST, LEG, 1)
    with caplog.at_level(logging.INFO):
        await make_job(repo, adapter).run_once()
    text = caplog.text
    assert derived not in text
    assert USER not in text
    assert "CROSS" not in text
    assert "leverage" not in text.lower()
    assert adapter.set_calls == 0
