"""Manual resolution of NEEDS_REVIEW and UNCLEAR legs. Postgres skips locally."""

from __future__ import annotations

import asyncio
import logging
from decimal import Decimal
from uuid import UUID

import pytest
from tests.engine.executor_support import (
    NOW,
    OTHER_USER,
    USER,
    FakeClock,
    FakeSleeper,
    FaultRepo,
    pending_exec_leg,
    store_action,
)
from tests.engine.recovery_support import (
    LEG,
    READY,
    REQUEST,
    LookupProvider,
    ScriptedLookup,
    client_id_for,
    make_job,
    make_lookup_order,
    seed_pending,
    seed_sending,
    seed_unclear,
)

from pluri_api.domain.enums import OrderStatus, RequestType
from pluri_api.engine.enums import (
    ActionStatus,
    ActorKind,
    AttemptState,
    LegStatus,
    ManualResolution,
)
from pluri_api.engine.machine import derive_action_status, fold
from pluri_api.engine.manual import (
    ManualResolutionCode,
    ManualResolutionConfig,
    ManualResolutionService,
)
from pluri_api.engine.models import (
    AdapterPlaced,
    AdapterUnclear,
    AttemptStarted,
    FillUpdate,
    LookupFound,
)
from pluri_api.engine.recovery import RecoveryResult
from pluri_api.engine.repository import NotFound, StorageBusy, StorageIntegrityError
from pluri_api.engine.serialization import event_from_payload

NOTE = "checked-by-hand"
ACTOR = "op1"
OTHER_ACTOR = "op2"


def _service(repo, *, sleeper: FakeSleeper | None = None) -> ManualResolutionService:
    return ManualResolutionService(
        repo,
        FakeClock(NOW),
        sleeper or FakeSleeper(),
        ManualResolutionConfig(),
    )


async def _seed_needs_review(repo) -> None:
    stored = await seed_unclear(repo)
    await repo.apply_event(
        stored.leg_id,
        LookupFound(
            sequence=3,
            attempt_no=1,
            order_status=OrderStatus.PARTIALLY_FILLED,
            filled_quantity=Decimal("1.5"),
            exchange_order_id="oid-1",
        ),
        NOW,
    )


async def _seed_placed_review(repo) -> None:
    started = await seed_sending(repo)
    opened = await repo.apply_event(
        started.leg_id,
        AdapterPlaced(
            sequence=2,
            attempt_no=1,
            order_status=OrderStatus.OPEN,
            filled_quantity=Decimal("0"),
            exchange_order_id="oid-1",
        ),
        NOW,
    )
    await repo.apply_event(
        opened.leg_id,
        FillUpdate(
            sequence=3,
            attempt_no=1,
            order_status=OrderStatus.FILLED,
            filled_quantity=Decimal("2"),
            exchange_order_id="oid-1",
        ),
        NOW,
    )


async def _folded(repo, leg) -> None:
    events = [
        event_from_payload(row.payload) for row in await repo.list_events(USER, leg.leg_id)
    ]
    initial = pending_exec_leg(request_id=REQUEST, leg_id=LEG)
    assert fold(initial, events) == leg


async def _resolve(
    service: ManualResolutionService,
    *,
    resolution: ManualResolution,
    filled: str,
    actor: str = ACTOR,
    note: str = NOTE,
    user_id: str = USER,
    leg_id: UUID = LEG,
    exchange_order_id: str | None = "oid-1",
):
    return await service.resolve(
        user_id,
        leg_id,
        resolution,
        Decimal(filled),
        exchange_order_id,
        note,
        actor,
        ActorKind.OPERATOR,
    )


@pytest.mark.parametrize("start", ["needs_review", "unclear"])
@pytest.mark.parametrize(
    ("resolution", "filled", "status", "attempt_state"),
    [
        (ManualResolution.FILLED, "1", LegStatus.FILLED, AttemptState.PLACED),
        (ManualResolution.CANCELLED, "0.4", LegStatus.CANCELLED, AttemptState.PLACED),
        (ManualResolution.NOT_PLACED, "0", LegStatus.NOT_PLACED, None),
    ],
)
async def test_happy_path_resolves_review_and_unclear(
    engine_store, start, resolution, filled, status, attempt_state
) -> None:
    repo = engine_store.repo
    if start == "needs_review":
        await _seed_needs_review(repo)
    else:
        await seed_unclear(repo)
    result = await _resolve(_service(repo), resolution=resolution, filled=filled)
    assert result.code is ManualResolutionCode.RESOLVED
    assert result.leg.status is status
    assert result.leg.filled_quantity == Decimal(filled)
    if attempt_state is not None:
        assert result.leg.attempts[-1].state is attempt_state
    stored = await repo.get_leg(USER, LEG)
    assert stored == result.leg
    await _folded(repo, stored)
    payload = (await repo.list_events(USER, LEG))[-1].payload
    assert payload["type"] == "ManualResolved"
    assert payload["actor"] == ACTOR
    assert payload["actor_kind"] == ActorKind.OPERATOR.value
    assert payload["note"] == NOTE
    assert payload["resolution"] == resolution.value
    assert payload["filled_quantity"] == filled


class KindReadRepo(FaultRepo):
    """TEST ONLY. Makes the action-kind read fail."""

    def __init__(self, inner, error: BaseException) -> None:
        super().__init__(inner)
        self.error = error

    async def get_action(self, user_id: str, request_id: UUID):
        del user_id, request_id
        raise self.error


@pytest.mark.parametrize(
    "error",
    [
        StorageBusy("storage is busy"),
        StorageIntegrityError("storage integrity check failed"),
        NotFound("action was not found"),
    ],
)
async def test_kind_read_error_writes_nothing(engine_store, error) -> None:
    inner = engine_store.repo
    stored = await seed_unclear(inner)
    before = await inner.list_events(USER, LEG)
    repo = KindReadRepo(inner, error)
    with pytest.raises(type(error)):
        await _resolve(
            _service(repo),
            resolution=ManualResolution.CANCELLED,
            filled="0",
        )
    assert await inner.get_leg(USER, LEG) == stored
    assert await inner.list_events(USER, LEG) == before


async def test_other_user_leg_is_not_found_and_writes_nothing(engine_store) -> None:
    repo = engine_store.repo
    stored = await seed_unclear(repo)
    before = await repo.list_events(USER, LEG)
    with pytest.raises(NotFound):
        await _resolve(
            _service(repo),
            resolution=ManualResolution.CANCELLED,
            filled="0",
            user_id=OTHER_USER,
        )
    assert await repo.get_leg(USER, LEG) == stored
    assert await repo.list_events(USER, LEG) == before


@pytest.mark.parametrize(
    "status_seed",
    ["pending", "sending", "open"],
)
async def test_ineligible_status_writes_nothing(engine_store, status_seed) -> None:
    repo = engine_store.repo
    if status_seed == "pending":
        await seed_pending(repo)
    elif status_seed == "sending":
        await seed_sending(repo)
    else:
        started = await seed_sending(repo)
        await repo.apply_event(
            started.leg_id,
            AdapterPlaced(
                sequence=2,
                attempt_no=1,
                order_status=OrderStatus.OPEN,
                filled_quantity=Decimal("0"),
                exchange_order_id="oid-1",
            ),
            NOW,
        )
    before = await repo.get_leg(USER, LEG)
    events = await repo.list_events(USER, LEG)
    result = await _resolve(_service(repo), resolution=ManualResolution.FILLED, filled="1")
    assert result.code is ManualResolutionCode.NOT_ELIGIBLE
    assert await repo.get_leg(USER, LEG) == before
    assert await repo.list_events(USER, LEG) == events


@pytest.mark.parametrize(
    ("resolution", "filled"),
    [
        (ManualResolution.FILLED, "0.4"),
        (ManualResolution.CANCELLED, "1.1"),
        (ManualResolution.NOT_PLACED, "0.2"),
    ],
)
async def test_invalid_quantities_write_nothing(engine_store, resolution, filled) -> None:
    repo = engine_store.repo
    stored = await seed_unclear(repo)
    events = await repo.list_events(USER, LEG)
    result = await _resolve(_service(repo), resolution=resolution, filled=filled)
    assert result.code is ManualResolutionCode.INVALID
    assert await repo.get_leg(USER, LEG) == stored
    assert await repo.list_events(USER, LEG) == events


async def test_not_placed_is_invalid_when_last_attempt_is_placed(engine_store) -> None:
    repo = engine_store.repo
    await _seed_placed_review(repo)
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.NEEDS_REVIEW
    assert stored.attempts[-1].state is AttemptState.PLACED
    result = await _resolve(
        _service(repo), resolution=ManualResolution.NOT_PLACED, filled="0"
    )
    assert result.code is ManualResolutionCode.INVALID
    assert await repo.get_leg(USER, LEG) == stored


async def test_identical_repeat_is_resolved_and_writes_nothing(engine_store) -> None:
    repo = engine_store.repo
    await seed_unclear(repo)
    service = _service(repo)
    first = await _resolve(service, resolution=ManualResolution.CANCELLED, filled="0.4")
    events = await repo.list_events(USER, LEG)
    second = await _resolve(service, resolution=ManualResolution.CANCELLED, filled="0.4")
    assert first.code is ManualResolutionCode.RESOLVED
    assert second.code is ManualResolutionCode.RESOLVED
    assert second.leg == first.leg
    assert await repo.list_events(USER, LEG) == events


async def test_two_operators_different_resolutions_one_wins(engine_store) -> None:
    repo = engine_store.repo
    await seed_unclear(repo)
    service = _service(repo)
    first, second = await asyncio.gather(
        _resolve(
            service,
            resolution=ManualResolution.FILLED,
            filled="1",
            actor=ACTOR,
        ),
        _resolve(
            service,
            resolution=ManualResolution.CANCELLED,
            filled="0",
            actor=OTHER_ACTOR,
        ),
    )
    codes = {first.code, second.code}
    assert ManualResolutionCode.RESOLVED in codes
    assert codes <= {
        ManualResolutionCode.RESOLVED,
        ManualResolutionCode.CONFLICT,
        ManualResolutionCode.INVALID,
    }
    assert ManualResolutionCode.RESOLVED in {first.code, second.code}
    losers = [item for item in (first, second) if item.code is not ManualResolutionCode.RESOLVED]
    assert len(losers) == 1
    events = await repo.list_events(USER, LEG)
    sequences = [row.sequence for row in events]
    assert sequences == list(range(1, len(sequences) + 1))
    stored = await repo.get_leg(USER, LEG)
    await _folded(repo, stored)


async def test_storage_busy_then_success_resolves(engine_store) -> None:
    wrapped = FaultRepo(engine_store.repo)
    await seed_unclear(wrapped)
    wrapped.busy_on_outcome = 2
    sleeper = FakeSleeper()
    result = await _resolve(
        _service(wrapped, sleeper=sleeper),
        resolution=ManualResolution.CANCELLED,
        filled="0",
    )
    assert result.code is ManualResolutionCode.RESOLVED
    assert result.leg.status is LegStatus.CANCELLED
    assert sleeper.calls == [0.2, 0.5]


async def test_permanent_storage_busy_leaves_the_leg_unchanged(engine_store) -> None:
    wrapped = FaultRepo(engine_store.repo)
    stored = await seed_unclear(wrapped)
    wrapped.busy_on_outcome = 20
    result = await _resolve(
        _service(wrapped), resolution=ManualResolution.CANCELLED, filled="0"
    )
    assert result.code is ManualResolutionCode.WRITE_FAILED
    assert await wrapped.get_leg(USER, LEG) == stored
    assert (await wrapped.list_events(USER, LEG))[-1].event_type == "AdapterUnclear"


async def test_integrity_error_is_write_failed(engine_store) -> None:
    class IntegrityRepo(FaultRepo):
        async def apply_event(self, leg_id, event, now_ms):
            if type(event).__name__ == "ManualResolved":
                raise StorageIntegrityError("storage integrity check failed")
            return await super().apply_event(leg_id, event, now_ms)

    wrapped = IntegrityRepo(engine_store.repo)
    stored = await seed_unclear(wrapped)
    result = await _resolve(
        _service(wrapped), resolution=ManualResolution.FILLED, filled="1"
    )
    assert result.code is ManualResolutionCode.WRITE_FAILED
    assert await wrapped.get_leg(USER, LEG) == stored


async def test_unmapped_unclear_leg_can_be_cancelled_and_leaves_recovery(
    engine_store,
) -> None:
    repo = engine_store.repo
    stored = await seed_unclear(repo)
    adapter = ScriptedLookup(
        result=make_lookup_order(
            client_order_id=client_id_for(stored),
            status=OrderStatus.UNKNOWN,
            filled=Decimal("0.4"),
        )
    )
    report = await make_job(repo, LookupProvider(adapter), clock=FakeClock(READY)).run_once()
    assert report.legs[0].result is RecoveryResult.FOUND_UNMAPPED
    result = await _resolve(
        _service(repo), resolution=ManualResolution.CANCELLED, filled="0.4"
    )
    assert result.code is ManualResolutionCode.RESOLVED
    assert result.leg.status is LegStatus.CANCELLED
    assert result.leg.filled_quantity == Decimal("0.4")
    later = await make_job(repo, LookupProvider(adapter), clock=FakeClock(READY)).run_once()
    assert later.legs == ()
    open_attempts = await repo.list_open_attempts_for_recovery()
    assert all(item.leg.leg_id != LEG for item in open_attempts)


async def test_overfill_needs_review_resolution_makes_action_terminal(engine_store) -> None:
    repo = engine_store.repo
    await _seed_needs_review(repo)
    before = await repo.get_action(USER, REQUEST)
    assert derive_action_status(before[1]) is ActionStatus.NEEDS_ATTENTION
    result = await _resolve(
        _service(repo), resolution=ManualResolution.CANCELLED, filled="0.4"
    )
    assert result.code is ManualResolutionCode.RESOLVED
    after = await repo.get_action(USER, REQUEST)
    status = derive_action_status(after[1])
    assert status in {
        ActionStatus.COMPLETED,
        ActionStatus.COMPLETED_WITH_FAILURES,
        ActionStatus.FAILED,
    }


async def test_logs_omit_note_and_actor(engine_store, caplog) -> None:
    repo = engine_store.repo
    await seed_unclear(repo)
    with caplog.at_level(logging.INFO):
        result = await _resolve(
            _service(repo),
            resolution=ManualResolution.CANCELLED,
            filled="0.4",
            note="do-not-log-this-note",
            actor="secretactor",
        )
    assert result.code is ManualResolutionCode.RESOLVED
    text = caplog.text
    assert "do-not-log-this-note" not in text
    assert "secretactor" not in text
    assert str(LEG) in text
    assert ManualResolutionCode.RESOLVED.value in text
    assert ActorKind.OPERATOR.value in text


async def _seed_kind_unclear(repo, kind: RequestType) -> None:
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
            not_before_lookup_ms=NOW + 1_000,
            claim_id="claim1",
        ),
        NOW,
    )
    await repo.apply_event(
        LEG,
        AdapterUnclear(sequence=2, attempt_no=1, conclusive_after_ms=NOW + 2_000),
        NOW,
    )


@pytest.mark.parametrize("kind", [RequestType.OPEN, RequestType.CLOSE])
async def test_order_kinds_refuse_operation_done(engine_store, kind) -> None:
    repo = engine_store.repo
    await _seed_kind_unclear(repo, kind)
    stored = await repo.get_leg(USER, LEG)
    events = await repo.list_events(USER, LEG)
    result = await _resolve(
        _service(repo), resolution=ManualResolution.OPERATION_DONE, filled="0"
    )
    assert result.code is ManualResolutionCode.INVALID
    assert await repo.get_leg(USER, LEG) == stored
    assert await repo.list_events(USER, LEG) == events


@pytest.mark.parametrize(
    "kind",
    [RequestType.CANCEL, RequestType.CANCEL_ALL, RequestType.SET_LEVERAGE],
)
@pytest.mark.parametrize(
    "resolution",
    [ManualResolution.FILLED, ManualResolution.CANCELLED],
)
async def test_operation_kinds_refuse_filled_and_cancelled(
    engine_store, kind, resolution
) -> None:
    repo = engine_store.repo
    await _seed_kind_unclear(repo, kind)
    stored = await repo.get_leg(USER, LEG)
    events = await repo.list_events(USER, LEG)
    result = await _resolve(_service(repo), resolution=resolution, filled="0")
    assert result.code is ManualResolutionCode.INVALID
    assert await repo.get_leg(USER, LEG) == stored
    assert await repo.list_events(USER, LEG) == events


@pytest.mark.parametrize(
    "kind",
    [RequestType.CANCEL, RequestType.CANCEL_ALL, RequestType.SET_LEVERAGE],
)
async def test_operation_kinds_accept_operation_done(engine_store, kind) -> None:
    repo = engine_store.repo
    await _seed_kind_unclear(repo, kind)
    result = await _resolve(
        _service(repo), resolution=ManualResolution.OPERATION_DONE, filled="0"
    )
    assert result.code is ManualResolutionCode.RESOLVED
    assert result.leg.status is LegStatus.DONE
    assert result.leg.filled_quantity == Decimal("0")
    assert result.leg.attempts[-1].state is AttemptState.PLACED
    await _folded(repo, result.leg)


@pytest.mark.parametrize(
    "kind",
    [RequestType.CANCEL, RequestType.CANCEL_ALL, RequestType.SET_LEVERAGE],
)
async def test_operation_kinds_accept_not_placed(engine_store, kind) -> None:
    repo = engine_store.repo
    await _seed_kind_unclear(repo, kind)
    result = await _resolve(
        _service(repo), resolution=ManualResolution.NOT_PLACED, filled="0"
    )
    assert result.code is ManualResolutionCode.RESOLVED
    assert result.leg.status is LegStatus.NOT_PLACED
