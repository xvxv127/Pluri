"""CLOSE legs that are not PENDING must not read positions or write. SIMULATED."""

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
from tests.engine.test_executor_close import ScriptedClose, _position

from pluri_api.domain.enums import OrderStatus, RequestType
from pluri_api.engine.close_plan import NO_POSITION
from pluri_api.engine.enums import LegStatus
from pluri_api.engine.executor import ResultCode
from pluri_api.engine.models import (
    AdapterNotSent,
    AdapterPlaced,
    AdapterRejected,
    AdapterUnclear,
    AttemptStarted,
    LookupNotFound,
    OperationDone,
    PreflightFailed,
)
from pluri_api.engine.presend import PreSendResult
from pluri_api.exchanges.session import AdapterSession

REQUEST = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa9")
LEG = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbb9")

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


class CountingClose(ScriptedClose):
    """TEST ONLY. Counts position reads and close sends."""

    def __init__(self) -> None:
        super().__init__(positions=[_position()])
        self.position_reads = 0

    async def get_positions(self, session: AdapterSession):
        self.position_reads += 1
        return await super().get_positions(session)


async def _store_close(repo) -> None:
    await store_action(
        repo,
        REQUEST,
        (pending_exec_leg(request_id=REQUEST, leg_id=LEG),),
        kind=RequestType.CLOSE,
    )


async def _seed_status(repo, status: LegStatus) -> None:
    await _store_close(repo)
    if status is LegStatus.SKIPPED_INVALID:
        await repo.apply_event(
            LEG, PreflightFailed(sequence=1, reason="NO_POSITION"), NOW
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
            LookupNotFound(sequence=3, attempt_no=1, now_ms=NOW + 2_000),
            NOW,
        )
        return
    if status is LegStatus.DONE:
        await repo.apply_event(
            LEG, OperationDone(sequence=2, attempt_no=1), NOW
        )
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


class _AlwaysPass:
    async def check(self, leg, spec, session, adapter):
        del leg, spec, session, adapter
        return PreSendResult(ok=True, reason_code="")


@pytest.mark.parametrize("status", _NOT_PENDING)
@pytest.mark.parametrize("entry", ["execute_stored_action", "send_leg"])
async def test_non_pending_close_is_refused_before_any_read(
    engine_store, status, entry
) -> None:
    repo = engine_store.repo
    await _seed_status(repo, status)
    before_leg = await repo.get_leg(USER, LEG)
    before_events = await repo.list_events(USER, LEG)
    assert before_leg.status is status
    adapter = CountingClose()
    provider = FakeProvider(default=adapter)
    executor = make_executor(repo, provider, presend_checker=_AlwaysPass())
    if entry == "execute_stored_action":
        report = await executor.execute_stored_action(USER, REQUEST)
        result = report.legs[0].result
        reported = report.legs[0].leg
    else:
        reported_leg = await executor.send_leg(
            USER, LEG, {LEG: plan_intent()}
        )
        result = reported_leg.result
        reported = reported_leg.leg
    assert result is ResultCode.SKIPPED_NOT_PENDING
    assert adapter.position_reads == 0
    assert adapter.close_calls == []
    assert provider.opened == []
    stored = await repo.get_leg(USER, LEG)
    assert stored == before_leg
    assert reported == before_leg
    assert await repo.list_events(USER, LEG) == before_events


class RacingChecker:
    """TEST ONLY. While the check runs, another caller finishes the leg."""

    def __init__(self, repo, finish: str) -> None:
        self.repo = repo
        self.finish = finish
        self.calls = 0

    async def check(self, leg, spec, session, adapter):
        del leg, spec, session, adapter
        self.calls += 1
        await self.repo.apply_event(
            LEG,
            AttemptStarted(
                sequence=1,
                attempt_no=1,
                not_before_lookup_ms=NOW + 1_000,
                claim_id="other-claim",
            ),
            NOW,
        )
        if self.finish == "FILLED":
            await self.repo.apply_event(
                LEG,
                AdapterPlaced(
                    sequence=2,
                    attempt_no=1,
                    order_status=OrderStatus.FILLED,
                    filled_quantity=Decimal("1"),
                    exchange_order_id="oid-other",
                ),
                NOW,
            )
        return PreSendResult(ok=False, reason_code=NO_POSITION)


@pytest.mark.parametrize("finish", ["SENDING", "FILLED"])
@pytest.mark.parametrize("entry", ["execute_stored_action", "send_leg"])
async def test_race_during_check_does_not_write_preflight_or_send(
    engine_store, finish, entry
) -> None:
    repo = engine_store.repo
    await _store_close(repo)
    adapter = CountingClose()
    checker = RacingChecker(repo, finish)
    executor = make_executor(
        repo, FakeProvider(default=adapter), presend_checker=checker
    )
    if entry == "execute_stored_action":
        report = await executor.execute_stored_action(USER, REQUEST)
        result = report.legs[0].result
    else:
        result = (await executor.send_leg(USER, LEG, {LEG: plan_intent()})).result
    stored = await repo.get_leg(USER, LEG)
    events = await repo.list_events(USER, LEG)
    assert checker.calls == 1
    assert adapter.close_calls == []
    assert all(row.event_type != "PreflightFailed" for row in events)
    if finish == "SENDING":
        assert stored.status is LegStatus.SENDING
        assert [row.event_type for row in events] == ["AttemptStarted"]
        assert result is ResultCode.CLAIMED_BY_OTHER
    else:
        assert stored.status is LegStatus.FILLED
        assert [row.event_type for row in events] == ["AttemptStarted", "AdapterPlaced"]
        assert result is ResultCode.SKIPPED_NOT_PENDING
