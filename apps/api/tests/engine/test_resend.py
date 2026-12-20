"""Explicit re-send of a failed leg. Postgres skips locally. SIMULATED fakes only."""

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
    LEG,
    READY,
    REQUEST,
    LookupProvider,
    ScriptedLookup,
    make_job,
    make_lookup_order,
    seed_pending,
    seed_sending,
    seed_unclear,
)
from tests.pause_support import AllowAllGate

from pluri_api.domain.enums import OrderStatus
from pluri_api.domain.errors import ExchangeDown, ExchangeRejected, RateLimited, UnknownOutcome
from pluri_api.domain.ids import derive_client_order_id
from pluri_api.engine.enums import AttemptState, LegStatus
from pluri_api.engine.executor import LegReport, ResultCode
from pluri_api.engine.machine import fold
from pluri_api.engine.models import (
    AdapterNotSent,
    AdapterPlaced,
    CancelConfirmed,
    EngineEvent,
    FillUpdate,
    Leg,
    PreflightFailed,
)
from pluri_api.engine.recovery import RecoveryResult
from pluri_api.engine.repository import NotFound, StorageBusy
from pluri_api.engine.resend import (
    PreflightResult,
    ResendCode,
    ResendConfig,
    ResendService,
)
from pluri_api.engine.serialization import event_from_payload
from pluri_api.engine.specs import OrderSpec
from pluri_api.exchanges.session import AdapterSession

NOTE_PRICE = "12.5"
NOTE_SIZE = "1"


class RecordingRepo(FaultRepo):
    """TEST ONLY. Records event type names in write order."""

    def __init__(self, inner) -> None:
        super().__init__(inner)
        self.written: list[str] = []

    async def apply_event(self, leg_id: UUID, event: EngineEvent, now_ms: int) -> Leg:
        stored = await super().apply_event(leg_id, event, now_ms)
        self.written.append(type(event).__name__)
        return stored


class ResendAdapter:
    """SIMULATED adapter with lookup and place. Not a real exchange."""

    def __init__(
        self,
        placer: ScriptedAdapter | None = None,
        lookup: ScriptedLookup | None = None,
    ) -> None:
        self.placer = placer or ScriptedAdapter()
        self.lookup = lookup or ScriptedLookup(result=None)
        self.order: list[str] = []
        self.lookup_by_id: dict[str, object] = {}

    @property
    def calls(self):
        return self.placer.calls

    async def place_order(self, session: AdapterSession, intent):
        self.order.append("place")
        return await self.placer.place_order(session, intent)

    async def get_order_by_client_id(self, session, instrument, client_order_id):
        self.order.append("lookup")
        if client_order_id in self.lookup_by_id:
            self.lookup.lookups.append(client_order_id)
            found = self.lookup_by_id[client_order_id]
            if isinstance(found, BaseException):
                raise found
            return found
        return await self.lookup.get_order_by_client_id(session, instrument, client_order_id)


class FakePreflight:
    """SIMULATED preflight. Records the spec it was given."""

    def __init__(self, *, ok: bool = True, error: BaseException | None = None) -> None:
        self.ok = ok
        self.error = error
        self.specs: list[OrderSpec] = []

    async def check(self, spec: OrderSpec, session: AdapterSession) -> PreflightResult:
        del session
        self.specs.append(spec)
        if self.error is not None:
            raise self.error
        if self.ok:
            return PreflightResult(True, "OK")
        return PreflightResult(False, "RULE")


def _service(repo, adapter: ResendAdapter, preflight: FakePreflight | None = None, **kwargs):
    clock = kwargs.get("clock") or FakeClock(NOW)
    sleeper = kwargs.get("sleeper") or FakeSleeper()
    provider = FakeProvider(default=adapter)
    executor = make_executor(repo, provider, clock=clock, sleeper=sleeper)
    return ResendService(
        repo,
        executor,
        provider,
        preflight or FakePreflight(),
        clock,
        sleeper,
        kwargs.get("config") or ResendConfig(),
        pause_gate=kwargs.get("pause_gate") or AllowAllGate(),
    )


async def _folded(repo, leg: Leg) -> None:
    events = [
        event_from_payload(row.payload) for row in await repo.list_events(USER, leg.leg_id)
    ]
    initial = pending_exec_leg(request_id=REQUEST, leg_id=LEG)
    assert fold(initial, events) == leg


_SECOND_RESEND_CODES = {
    ResendCode.ALREADY_IN_PROGRESS,
    ResendCode.CONFLICT,
    ResendCode.NOT_RESENDABLE,
    ResendCode.RESENT_CLAIMED_BY_OTHER,
}


async def _assert_one_concurrent_resend(repo, adapter, first, second, calls_before: int) -> None:
    codes = [first.code, second.code]
    assert codes.count(ResendCode.RESENT_SENT) == 1
    other = first.code if second.code == ResendCode.RESENT_SENT else second.code
    assert other in _SECOND_RESEND_CODES
    assert calls_before == 0
    assert len(adapter.calls) == 1
    stored = await repo.get_leg(USER, LEG)
    events = await repo.list_events(USER, LEG)
    new_attempt = stored.attempts[-1].attempt_no
    started = [
        row
        for row in events
        if row.event_type == "AttemptStarted" and row.payload["attempt_no"] == new_attempt
    ]
    assert len(started) == 1
    sequences = [row.sequence for row in events]
    assert sequences == list(range(1, len(sequences) + 1))
    await _folded(repo, stored)


async def _first_send(repo, adapter: ResendAdapter) -> Leg:
    await store_action(repo, REQUEST, (pending_exec_leg(request_id=REQUEST, leg_id=LEG),))
    executor = make_executor(repo, FakeProvider(default=adapter))
    await executor.execute_action(USER, REQUEST, {LEG: plan_intent()})
    return await repo.get_leg(USER, LEG)


async def _seed_rejected(repo) -> tuple[ResendAdapter, Leg]:
    adapter = ResendAdapter(ScriptedAdapter(error=ExchangeRejected("no", "E1", "hidden")))
    leg = await _first_send(repo, adapter)
    assert leg.status is LegStatus.REJECTED
    return adapter, leg


async def _seed_failed_not_sent(repo) -> Leg:
    await seed_sending(repo)
    return await repo.apply_event(
        LEG,
        AdapterNotSent(sequence=2, attempt_no=1, reason="connect"),
        NOW,
    )


async def _seed_not_placed(repo) -> Leg:
    await seed_unclear(repo)
    adapter = ScriptedLookup(result=None)
    clock = FakeClock(READY)
    report = await make_job(
        repo, LookupProvider(adapter), clock=clock, sleeper=FakeSleeper(clock)
    ).run_once()
    assert report.legs[0].result is RecoveryResult.RESOLVED_NOT_PLACED
    return await repo.get_leg(USER, LEG)


@pytest.mark.parametrize("start", ["rejected", "not_placed", "failed_not_sent"])
async def test_happy_path_resends_each_failed_status(engine_store, start) -> None:
    repo = RecordingRepo(engine_store.repo)
    if start == "rejected":
        adapter, before = await _seed_rejected(repo)
    elif start == "not_placed":
        before = await _seed_not_placed(repo)
        adapter = ResendAdapter()
    else:
        before = await _seed_failed_not_sent(repo)
        adapter = ResendAdapter()
    adapter.placer.status = OrderStatus.FILLED
    adapter.placer.error = None
    adapter.order.clear()
    adapter.placer.calls.clear()
    old_ids = [attempt.client_order_id for attempt in before.attempts]
    spec = await repo.get_order_spec(USER, LEG)
    preflight = FakePreflight()
    repo.written.clear()
    result = await _service(repo, adapter, preflight).resend(USER, LEG)
    assert result.code is ResendCode.RESENT_SENT
    assert adapter.order[0] == "lookup"
    assert "place" in adapter.order
    assert adapter.order.index("lookup") < adapter.order.index("place")
    assert repo.written.index("ResendRequested") < repo.written.index("AttemptStarted")
    assert len(adapter.calls) == 1
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.FILLED
    assert stored.attempts[-1].attempt_no == len(before.attempts) + 1
    new_id = stored.attempts[-1].client_order_id
    assert new_id == derive_client_order_id(REQUEST, LEG, stored.attempts[-1].attempt_no)
    assert new_id not in old_ids
    assert preflight.specs == [spec]
    assert adapter.calls[0].quantity == spec.quantity
    assert adapter.calls[0].limit_price == spec.limit_price
    await _folded(repo, stored)


async def test_other_user_is_not_found_and_nothing_is_called(engine_store) -> None:
    repo = engine_store.repo
    adapter, stored = await _seed_rejected(repo)
    adapter.order.clear()
    adapter.placer.calls.clear()
    with pytest.raises(NotFound):
        await _service(repo, adapter).resend(OTHER_USER, LEG)
    assert adapter.order == []
    assert adapter.calls == []
    assert await repo.get_leg(USER, LEG) == stored


@pytest.mark.parametrize(
    "seed",
    [
        "pending",
        "sending",
        "unclear",
        "open",
        "partial",
        "filled",
        "cancelled",
        "skipped",
        "needs_review",
    ],
)
async def test_non_resendable_status_does_not_lookup_or_write(engine_store, seed) -> None:
    repo = engine_store.repo
    adapter = ResendAdapter()
    if seed == "pending":
        await seed_pending(repo)
    elif seed == "sending":
        await seed_sending(repo)
    elif seed == "unclear":
        await seed_unclear(repo)
    elif seed == "skipped":
        await seed_pending(repo)
        await repo.apply_event(LEG, PreflightFailed(sequence=1, reason="too small"), NOW)
    elif seed in {"open", "partial", "cancelled", "needs_review"}:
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
        if seed == "partial":
            await repo.apply_event(
                opened.leg_id,
                FillUpdate(
                    sequence=3,
                    attempt_no=1,
                    order_status=OrderStatus.PARTIALLY_FILLED,
                    filled_quantity=Decimal("0.4"),
                    exchange_order_id="oid-1",
                ),
                NOW,
            )
        elif seed == "cancelled":
            await repo.apply_event(
                opened.leg_id, CancelConfirmed(sequence=3, attempt_no=1), NOW
            )
        elif seed == "needs_review":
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
    else:
        await _first_send(repo, adapter)
        adapter.order.clear()
        adapter.placer.calls.clear()
    before = await repo.get_leg(USER, LEG)
    events = await repo.list_events(USER, LEG)
    result = await _service(repo, adapter).resend(USER, LEG)
    assert result.code is ResendCode.NOT_RESENDABLE
    assert adapter.order == []
    assert await repo.get_leg(USER, LEG) == before
    assert await repo.list_events(USER, LEG) == events


async def test_third_attempt_allowed_fourth_blocked(engine_store) -> None:
    repo = engine_store.repo
    adapter, _leg = await _seed_rejected(repo)
    adapter.placer.error = ExchangeRejected("no", "E1", "hidden")
    first = await _service(repo, adapter).resend(USER, LEG)
    assert first.code is ResendCode.RESENT_REFUSED
    second = await _service(repo, adapter).resend(USER, LEG)
    assert second.code is ResendCode.RESENT_REFUSED
    stored = await repo.get_leg(USER, LEG)
    assert len(stored.attempts) == 3
    blocked = await _service(repo, adapter).resend(USER, LEG)
    assert blocked.code is ResendCode.TOO_MANY_ATTEMPTS
    assert len((await repo.get_leg(USER, LEG)).attempts) == 3


@pytest.mark.parametrize("fault", ["error", "timeout", "rate"])
async def test_lookup_failure_blocks_without_write_or_send(engine_store, fault) -> None:
    repo = engine_store.repo
    adapter, stored = await _seed_rejected(repo)
    adapter.placer.calls.clear()
    if fault == "error":
        adapter.lookup.error = RuntimeError("lookup down")
        config = ResendConfig()
    elif fault == "timeout":
        adapter.lookup.hang = True
        config = ResendConfig(lookup_timeout_s=0.01)
    else:
        adapter.lookup.error = RateLimited("slow", retry_after=1)
        config = ResendConfig()
    events = await repo.list_events(USER, LEG)
    result = await _service(repo, adapter, config=config).resend(USER, LEG)
    assert result.code is ResendCode.BLOCKED_LOOKUP_FAILED
    assert adapter.calls == []
    assert await repo.get_leg(USER, LEG) == stored
    assert await repo.list_events(USER, LEG) == events


@pytest.mark.parametrize(
    ("status", "filled"),
    [
        (OrderStatus.OPEN, Decimal("0")),
        (OrderStatus.FILLED, Decimal("1")),
        (OrderStatus.PARTIALLY_FILLED, Decimal("0.4")),
        (OrderStatus.CANCELLED, Decimal("0")),
    ],
)
async def test_found_old_order_moves_leg_to_needs_review(
    engine_store, status, filled
) -> None:
    repo = engine_store.repo
    adapter, stored = await _seed_rejected(repo)
    adapter.placer.calls.clear()
    adapter.lookup.result = make_lookup_order(
        client_order_id=stored.attempts[-1].client_order_id,
        status=status,
        filled=filled,
    )
    result = await _service(repo, adapter).resend(USER, LEG)
    assert result.code is ResendCode.BLOCKED_ORDER_FOUND
    assert result.leg.status is LegStatus.NEEDS_REVIEW
    assert adapter.calls == []
    assert (await repo.list_events(USER, LEG))[-1].event_type == "LookupFound"


async def test_found_rejected_lookup_continues_to_resend(engine_store) -> None:
    repo = engine_store.repo
    adapter, stored = await _seed_rejected(repo)
    adapter.placer.error = None
    adapter.placer.status = OrderStatus.FILLED
    adapter.placer.calls.clear()
    adapter.lookup.result = make_lookup_order(
        client_order_id=stored.attempts[-1].client_order_id,
        status=OrderStatus.REJECTED,
        filled=Decimal("0"),
    )
    result = await _service(repo, adapter).resend(USER, LEG)
    assert result.code is ResendCode.RESENT_SENT
    assert len(adapter.calls) == 1


async def test_unmapped_found_order_blocks_and_leaves_leg(engine_store) -> None:
    repo = engine_store.repo
    adapter, stored = await _seed_rejected(repo)
    adapter.placer.calls.clear()
    adapter.lookup.result = make_lookup_order(
        client_order_id=stored.attempts[-1].client_order_id,
        status=OrderStatus.UNKNOWN,
        filled=Decimal("0.4"),
    )
    events = await repo.list_events(USER, LEG)
    result = await _service(repo, adapter).resend(USER, LEG)
    assert result.code is ResendCode.BLOCKED_ORDER_FOUND
    assert await repo.get_leg(USER, LEG) == stored
    assert await repo.list_events(USER, LEG) == events
    assert adapter.calls == []


async def test_preflight_refusal_writes_nothing(engine_store) -> None:
    repo = engine_store.repo
    adapter, stored = await _seed_rejected(repo)
    adapter.placer.calls.clear()
    events = await repo.list_events(USER, LEG)
    result = await _service(repo, adapter, FakePreflight(ok=False)).resend(USER, LEG)
    assert result.code is ResendCode.PREFLIGHT_REFUSED
    assert result.reason_code == "RULE"
    assert adapter.calls == []
    assert await repo.get_leg(USER, LEG) == stored
    assert await repo.list_events(USER, LEG) == events


async def test_preflight_exception_fails_closed(engine_store) -> None:
    repo = engine_store.repo
    adapter, stored = await _seed_rejected(repo)
    adapter.placer.calls.clear()
    result = await _service(
        repo, adapter, FakePreflight(error=RuntimeError("check"))
    ).resend(USER, LEG)
    assert result.code is ResendCode.PREFLIGHT_REFUSED
    assert result.reason_code == "CHECK_FAILED"
    assert adapter.calls == []
    assert await repo.get_leg(USER, LEG) == stored


async def test_preflight_receives_the_stored_spec(engine_store) -> None:
    repo = engine_store.repo
    adapter, _stored = await _seed_rejected(repo)
    adapter.placer.error = None
    spec = await repo.get_order_spec(USER, LEG)
    preflight = FakePreflight()
    await _service(repo, adapter, preflight).resend(USER, LEG)
    assert preflight.specs == [spec]


async def test_two_simultaneous_resends_place_once(engine_store) -> None:
    repo = engine_store.repo
    adapter, _stored = await _seed_rejected(repo)
    adapter.placer.error = None
    adapter.placer.status = OrderStatus.FILLED
    adapter.placer.calls.clear()
    calls_before = len(adapter.calls)
    service = _service(repo, adapter)
    first, second = await asyncio.gather(service.resend(USER, LEG), service.resend(USER, LEG))
    await _assert_one_concurrent_resend(repo, adapter, first, second, calls_before)


async def test_storage_busy_then_success_resends(engine_store) -> None:
    wrapped = FaultRepo(engine_store.repo)
    adapter, _stored = await _seed_rejected(wrapped)
    adapter.placer.error = None
    wrapped.busy_on_outcome = 2
    sleeper = FakeSleeper()
    result = await _service(wrapped, adapter, sleeper=sleeper).resend(USER, LEG)
    assert result.code is ResendCode.RESENT_SENT
    assert sleeper.calls[:2] == [0.2, 0.5]


async def test_permanent_storage_busy_does_not_send(engine_store) -> None:
    wrapped = FaultRepo(engine_store.repo)
    adapter, stored = await _seed_rejected(wrapped)
    adapter.placer.calls.clear()
    wrapped.busy_on_outcome = 20
    result = await _service(wrapped, adapter).resend(USER, LEG)
    assert result.code is ResendCode.WRITE_FAILED
    assert adapter.calls == []
    assert await wrapped.get_leg(USER, LEG) == stored


async def test_unclear_resend_is_picked_up_by_recovery(engine_store) -> None:
    repo = engine_store.repo
    adapter, _stored = await _seed_rejected(repo)
    adapter.placer.error = UnknownOutcome("unclear")
    result = await _service(repo, adapter).resend(USER, LEG)
    assert result.code is ResendCode.RESENT_UNCLEAR
    assert result.leg.status is LegStatus.UNCLEAR
    open_attempts = await repo.list_open_attempts_for_recovery()
    assert any(item.leg.leg_id == LEG for item in open_attempts)


async def test_refused_resend_leaves_rejected_with_two_attempts(engine_store) -> None:
    repo = engine_store.repo
    adapter, _stored = await _seed_rejected(repo)
    adapter.placer.error = ExchangeRejected("no", "E1", "hidden")
    result = await _service(repo, adapter).resend(USER, LEG)
    assert result.code is ResendCode.RESENT_REFUSED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.REJECTED
    assert len(stored.attempts) == 2


async def test_not_sent_resend_maps_result(engine_store) -> None:
    repo = engine_store.repo
    adapter, _stored = await _seed_rejected(repo)
    adapter.placer.error = ExchangeDown("down")
    result = await _service(repo, adapter).resend(USER, LEG)
    assert result.code is ResendCode.RESENT_NOT_SENT
    assert result.leg.status is LegStatus.FAILED_NOT_SENT


async def test_claim_storage_failure_maps_not_started(engine_store) -> None:
    wrapped = FaultRepo(engine_store.repo)
    adapter, _stored = await _seed_rejected(wrapped)
    adapter.placer.error = None
    adapter.placer.calls.clear()
    wrapped.busy_on_started = 20
    result = await _service(wrapped, adapter).resend(USER, LEG)
    assert result.code is ResendCode.RESENT_NOT_STARTED
    stored = await wrapped.get_leg(USER, LEG)
    assert stored.status is LegStatus.PENDING
    assert adapter.calls == []


async def test_claimed_by_other_maps_result(engine_store) -> None:
    repo = engine_store.repo
    adapter, _stored = await _seed_rejected(repo)
    adapter.placer.error = None
    adapter.placer.calls.clear()
    service = _service(repo, adapter)

    async def claimed(user_id, leg_id, plan):
        del user_id, plan
        leg = await repo.get_leg(USER, leg_id)
        return LegReport(leg=leg, result=ResultCode.CLAIMED_BY_OTHER)

    service._executor.send_leg = claimed  # type: ignore[method-assign]
    result = await service.resend(USER, LEG)
    assert result.code is ResendCode.RESENT_CLAIMED_BY_OTHER
    assert adapter.calls == []


async def test_outcome_not_recorded_maps_result(engine_store) -> None:
    class OutcomeBusy(FaultRepo):
        async def apply_event(self, leg_id, event, now_ms):
            if type(event).__name__ in {
                "AdapterPlaced",
                "AdapterRejected",
                "AdapterNotSent",
                "AdapterUnclear",
            }:
                raise StorageBusy("storage is busy")
            return await FaultRepo.apply_event(self, leg_id, event, now_ms)

    wrapped = OutcomeBusy(engine_store.repo)
    adapter, _stored = await _seed_rejected(engine_store.repo)
    wrapped.inner = engine_store.repo
    adapter.placer.error = None
    result = await _service(wrapped, adapter).resend(USER, LEG)
    assert result.code is ResendCode.RESENT_OUTCOME_NOT_RECORDED
    assert (await wrapped.get_leg(USER, LEG)).status is LegStatus.SENDING


async def test_end_to_end_rejected_then_resend_filled(engine_store) -> None:
    repo = engine_store.repo
    adapter, _stored = await _seed_rejected(repo)
    adapter.placer.error = None
    adapter.placer.status = OrderStatus.FILLED
    result = await _service(repo, adapter).resend(USER, LEG)
    assert result.code is ResendCode.RESENT_SENT
    assert result.leg.status is LegStatus.FILLED


async def test_end_to_end_unclear_recovery_not_placed_then_resend(engine_store) -> None:
    repo = engine_store.repo
    adapter = ResendAdapter(ScriptedAdapter(error=UnknownOutcome("unclear")))
    leg = await _first_send(repo, adapter)
    assert leg.status is LegStatus.UNCLEAR
    await _seed_not_placed_from_existing(repo)
    adapter.placer.error = None
    adapter.placer.status = OrderStatus.FILLED
    result = await _service(repo, adapter).resend(USER, LEG)
    assert result.code is ResendCode.RESENT_SENT
    assert result.leg.status is LegStatus.FILLED
    assert len(result.leg.attempts) == 2


async def _seed_not_placed_from_existing(repo) -> None:
    lookup = ScriptedLookup(result=None)
    clock = FakeClock(NOW + 30_000)
    report = await make_job(
        repo, LookupProvider(lookup), clock=clock, sleeper=FakeSleeper(clock)
    ).run_once()
    assert report.legs[0].result is RecoveryResult.RESOLVED_NOT_PLACED


async def test_end_to_end_recovery_found_order_is_not_resendable(engine_store) -> None:
    repo = engine_store.repo
    adapter = ResendAdapter(ScriptedAdapter(error=UnknownOutcome("unclear")))
    stored = await _first_send(repo, adapter)
    lookup = ScriptedLookup(
        result=make_lookup_order(
            client_order_id=stored.attempts[-1].client_order_id,
            status=OrderStatus.FILLED,
            filled=Decimal("1"),
        )
    )
    report = await make_job(
        repo, LookupProvider(lookup), clock=FakeClock(NOW + 30_000)
    ).run_once()
    assert report.legs[0].result is RecoveryResult.RESOLVED_FOUND
    adapter.order.clear()
    result = await _service(repo, adapter).resend(USER, LEG)
    assert result.code is ResendCode.NOT_RESENDABLE
    assert adapter.order == []


async def test_cancelling_caller_does_not_lose_request_or_outcome(engine_store) -> None:
    repo = engine_store.repo
    adapter, _stored = await _seed_rejected(repo)
    adapter.placer.error = None
    adapter.placer.started = asyncio.Event()
    adapter.placer.gate = asyncio.Event()
    service = _service(repo, adapter)
    task = asyncio.create_task(service.resend(USER, LEG))
    await adapter.placer.started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    adapter.placer.gate.set()
    for _ in range(50):
        stored = await repo.get_leg(USER, LEG)
        if stored.status is LegStatus.FILLED:
            break
        await asyncio.sleep(0.01)
    stored = await repo.get_leg(USER, LEG)
    events = [row.event_type for row in await repo.list_events(USER, LEG)]
    assert "ResendRequested" in events
    assert stored.status is LegStatus.FILLED
    assert stored.attempts[-1].state is AttemptState.PLACED


async def test_logs_omit_ids_prices_sizes_and_notes(engine_store, caplog) -> None:
    repo = engine_store.repo
    adapter, stored = await _seed_rejected(repo)
    adapter.placer.error = None
    spec = await repo.get_order_spec(USER, LEG)
    with caplog.at_level(logging.INFO):
        result = await _service(repo, adapter).resend(USER, LEG)
    assert result.code is ResendCode.RESENT_SENT
    text = caplog.text
    assert stored.attempts[-1].client_order_id not in text
    assert result.leg.attempts[-1].client_order_id not in text
    assert NOTE_PRICE not in text
    assert spec.instrument.canonical_symbol not in text
    assert "hidden" not in text
    assert str(LEG) in text
    assert ResendCode.RESENT_SENT.value in text


async def test_frozen_clock_simultaneous_resends_place_once(engine_store) -> None:
    repo = engine_store.repo
    adapter, _stored = await _seed_rejected(repo)
    adapter.placer.error = None
    adapter.placer.status = OrderStatus.FILLED
    adapter.placer.calls.clear()
    calls_before = len(adapter.calls)
    clock = FakeClock(NOW)
    service = _service(repo, adapter, clock=clock)
    first, second = await asyncio.gather(service.resend(USER, LEG), service.resend(USER, LEG))
    await _assert_one_concurrent_resend(repo, adapter, first, second, calls_before)
    events = await repo.list_events(USER, LEG)
    assert [row.event_type for row in events].count("ResendRequested") == 1


async def _seed_two_rejected_attempts(repo) -> tuple[ResendAdapter, Leg]:
    adapter, _first = await _seed_rejected(repo)
    adapter.placer.error = ExchangeRejected("no", "E1", "hidden")
    resent = await _service(repo, adapter).resend(USER, LEG)
    assert resent.code is ResendCode.RESENT_REFUSED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.REJECTED
    assert len(stored.attempts) == 2
    adapter.placer.calls.clear()
    adapter.order.clear()
    return adapter, stored


@pytest.mark.parametrize("which", ["earlier", "last"])
async def test_found_order_on_named_attempt_blocks_resend(engine_store, which) -> None:
    repo = engine_store.repo
    adapter, stored = await _seed_two_rejected_attempts(repo)
    target = stored.attempts[0] if which == "earlier" else stored.attempts[-1]
    adapter.lookup_by_id[target.client_order_id] = make_lookup_order(
        client_order_id=target.client_order_id,
        status=OrderStatus.OPEN,
        filled=Decimal("0"),
    )
    events_before = await repo.list_events(USER, LEG)
    result = await _service(repo, adapter).resend(USER, LEG)
    assert result.code is ResendCode.BLOCKED_ORDER_FOUND
    assert result.leg.status is LegStatus.NEEDS_REVIEW
    assert adapter.calls == []
    events = await repo.list_events(USER, LEG)
    assert [row.event_type for row in events][-1] == "LookupFound"
    assert "ResendRequested" not in [row.event_type for row in events[len(events_before) :]]
    payload = events[-1].payload
    assert payload["attempt_no"] == target.attempt_no
    await _folded(repo, result.leg)


async def test_pending_after_resent_not_started_is_not_resendable(engine_store) -> None:
    wrapped = FaultRepo(engine_store.repo)
    adapter, _stored = await _seed_rejected(wrapped)
    adapter.placer.error = None
    adapter.placer.calls.clear()
    wrapped.busy_on_started = 20
    first = await _service(wrapped, adapter).resend(USER, LEG)
    assert first.code is ResendCode.RESENT_NOT_STARTED
    pending = await wrapped.get_leg(USER, LEG)
    assert pending.status is LegStatus.PENDING
    adapter.order.clear()
    adapter.placer.calls.clear()
    events = await wrapped.list_events(USER, LEG)
    second = await _service(wrapped, adapter).resend(USER, LEG)
    assert second.code is ResendCode.NOT_RESENDABLE
    assert adapter.order == []
    assert adapter.calls == []
    assert await wrapped.get_leg(USER, LEG) == pending
    assert await wrapped.list_events(USER, LEG) == events
