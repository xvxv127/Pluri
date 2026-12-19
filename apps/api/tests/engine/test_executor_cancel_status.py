"""Non-PENDING CANCEL and CANCEL_ALL legs must not read or write. SIMULATED."""

from __future__ import annotations

from decimal import Decimal
from uuid import UUID

import pytest
from tests.engine.executor_support import (
    NOW,
    USER,
    FakeProvider,
    make_executor,
    pending_exec_leg,
    plan_intent,
    store_action,
)
from tests.engine.test_executor_cancel import ScriptedCancel, ScriptedCancelAll, _target_order

from pluri_api.domain.enums import OrderStatus, RequestType
from pluri_api.engine.enums import LegStatus
from pluri_api.engine.executor import ResultCode
from pluri_api.engine.models import (
    AdapterNotSent,
    AdapterPlaced,
    AdapterRejected,
    AdapterUnclear,
    AttemptStarted,
    OperationDone,
    OperationNotApplied,
    PreflightFailed,
)
from pluri_api.engine.presend import CancelAllPreSendChecker, CancelPreSendChecker

REQUEST = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaa11")
LEG = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbb11")

_NOT_PENDING = (
    LegStatus.SENDING,
    LegStatus.UNCLEAR,
    LegStatus.OPEN,
    LegStatus.PARTIALLY_FILLED,
    LegStatus.FILLED,
    LegStatus.CANCELLED,
    LegStatus.REJECTED,
    LegStatus.NOT_PLACED,
    LegStatus.FAILED_NOT_SENT,
    LegStatus.SKIPPED_INVALID,
    LegStatus.NEEDS_REVIEW,
    LegStatus.DONE,
)


class CountingCancel(ScriptedCancel):
    """TEST ONLY. Counts lookups and cancel sends."""

    def __init__(self) -> None:
        super().__init__(found=_target_order(OrderStatus.OPEN))


class CountingCancelAll(ScriptedCancelAll):
    """TEST ONLY. Counts open-order reads and cancel-all sends."""


async def _store(repo, kind: RequestType) -> None:
    await store_action(
        repo,
        REQUEST,
        (pending_exec_leg(request_id=REQUEST, leg_id=LEG),),
        kind=kind,
    )


async def _seed_status(repo, kind: RequestType, status: LegStatus) -> None:
    await _store(repo, kind)
    if status is LegStatus.SKIPPED_INVALID:
        await repo.apply_event(
            LEG, PreflightFailed(sequence=1, reason="TARGET_NOT_FOUND"), NOW
        )
        return
    await repo.apply_event(
        LEG,
        AttemptStarted(
            sequence=1,
            attempt_no=1,
            not_before_lookup_ms=NOW + 1_000,
            claim_id="claim-status",
        ),
        NOW,
    )
    if status is LegStatus.SENDING:
        return
    if status is LegStatus.UNCLEAR:
        await repo.apply_event(
            LEG,
            AdapterUnclear(sequence=2, attempt_no=1, conclusive_after_ms=NOW + 2_000),
            NOW,
        )
        return
    if status is LegStatus.FAILED_NOT_SENT:
        await repo.apply_event(
            LEG, AdapterNotSent(sequence=2, attempt_no=1, reason="ExchangeDown"), NOW
        )
        return
    if status is LegStatus.REJECTED:
        await repo.apply_event(
            LEG,
            AdapterRejected(sequence=2, attempt_no=1, reason="ExchangeRejected"),
            NOW,
        )
        return
    if status is LegStatus.NOT_PLACED:
        await repo.apply_event(
            LEG,
            AdapterUnclear(sequence=2, attempt_no=1, conclusive_after_ms=NOW + 2_000),
            NOW,
        )
        await repo.apply_event(
            LEG,
            OperationNotApplied(sequence=3, attempt_no=1, now_ms=NOW + 2_000),
            NOW,
        )
        return
    if status is LegStatus.DONE:
        await repo.apply_event(LEG, OperationDone(sequence=2, attempt_no=1), NOW)
        return
    if status is LegStatus.NEEDS_REVIEW:
        await repo.apply_event(
            LEG,
            AdapterPlaced(
                sequence=2,
                attempt_no=1,
                order_status=OrderStatus.FILLED,
                filled_quantity=Decimal("2"),
                exchange_order_id="oid-over",
            ),
            NOW,
        )
        return
    placed = {
        LegStatus.OPEN: (OrderStatus.OPEN, Decimal("0")),
        LegStatus.PARTIALLY_FILLED: (OrderStatus.PARTIALLY_FILLED, Decimal("0.4")),
        LegStatus.FILLED: (OrderStatus.FILLED, Decimal("1")),
        LegStatus.CANCELLED: (OrderStatus.CANCELLED, Decimal("0")),
    }[status]
    await repo.apply_event(
        LEG,
        AdapterPlaced(
            sequence=2,
            attempt_no=1,
            order_status=placed[0],
            filled_quantity=placed[1],
            exchange_order_id="oid-status",
        ),
        NOW,
    )


@pytest.mark.parametrize("kind", [RequestType.CANCEL, RequestType.CANCEL_ALL])
@pytest.mark.parametrize("status", _NOT_PENDING)
@pytest.mark.parametrize("entry", ["execute_stored_action", "send_leg"])
async def test_non_pending_cancel_is_refused_before_any_read(
    engine_store, kind, status, entry
) -> None:
    repo = engine_store.repo
    await _seed_status(repo, kind, status)
    before_leg = await repo.get_leg(USER, LEG)
    before_events = await repo.list_events(USER, LEG)
    assert before_leg.status is status
    if kind is RequestType.CANCEL:
        adapter = CountingCancel()
        executor = make_executor(
            repo,
            FakeProvider(default=adapter),
            cancel_checker=CancelPreSendChecker(),
        )
    else:
        adapter = CountingCancelAll()
        executor = make_executor(
            repo,
            FakeProvider(default=adapter),
            cancel_all_checker=CancelAllPreSendChecker(),
        )
    provider = executor._provider
    if entry == "execute_stored_action":
        report = await executor.execute_stored_action(USER, REQUEST)
        result = report.legs[0].result
        reported = report.legs[0].leg
    else:
        reported_leg = await executor.send_leg(USER, LEG, {LEG: plan_intent()})
        result = reported_leg.result
        reported = reported_leg.leg
    assert result is ResultCode.SKIPPED_NOT_PENDING
    if kind is RequestType.CANCEL:
        assert adapter.lookups == []
        assert adapter.cancel_calls == []
    else:
        assert adapter.reads == 0
        assert adapter.cancel_all_calls == []
    assert provider.opened == []
    stored = await repo.get_leg(USER, LEG)
    assert stored == before_leg
    assert reported == before_leg
    assert await repo.list_events(USER, LEG) == before_events
