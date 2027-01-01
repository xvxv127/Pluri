"""Shared engine-repository contract. Importable by any implementation."""

import asyncio
from collections.abc import Callable
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from tests.engine.helpers import (
    CONCLUSIVE,
    LEG_ID,
    NOW_EARLY,
    NOW_LATE,
    ORDER_ID,
    OTHER_LEG_ID,
    REQUEST_ID,
    attempt,
    cancel_all_spec,
    cancel_spec,
    close_spec,
    default_spec,
    leg_in,
    leverage_spec,
    pending_leg,
    specs_for_action,
    with_leg_id,
)

from pluri_api.domain.enums import OrderStatus, RequestType
from pluri_api.engine.enums import ActorKind, AttemptState, LegStatus, ManualResolution
from pluri_api.engine.machine import IllegalTransition, fold
from pluri_api.engine.models import (
    Action,
    AdapterNotSent,
    AdapterPlaced,
    AdapterRejected,
    AdapterUnclear,
    AttemptStarted,
    CancelConfirmed,
    FillUpdate,
    Leg,
    LookupFound,
    LookupNotFound,
    LookupRejected,
    ManualResolved,
    OperationDone,
    PreflightFailed,
    ResendRequested,
)
from pluri_api.engine.repository import (
    EngineRepository,
    EventConflict,
    InjectedTestFailure,
    InvalidNewAction,
    LegIdConflict,
    NotFound,
    RequestIdConflict,
)
from pluri_api.engine.serialization import event_from_payload

USER = "user-1"
OTHER_USER = "user-2"
FINGERPRINT = "fp-1"
NOW = 1_000
OTHER_REQUEST_ID = REQUEST_ID.__class__("44444444-4444-4444-4444-444444444444")
UNKNOWN_LEG_ID = REQUEST_ID.__class__("55555555-5555-5555-5555-555555555555")


class RepositoryHarness:
    """One repository plus restart() over the same committed storage."""

    def __init__(
        self,
        repository: EngineRepository,
        restart: Callable[[], EngineRepository],
    ) -> None:
        self.repository = repository
        self._restart = restart

    def restart(self) -> EngineRepository:
        self.repository = self._restart()
        return self.repository


def _action(*legs) -> Action:
    return Action(request_id=REQUEST_ID, legs=legs or (pending_leg(),))


async def _create(repo: EngineRepository, action: Action | None = None, user: str = USER):
    stored = action or _action()
    return await repo.create_action(
        user,
        stored,
        RequestType.OPEN,
        FINGERPRINT,
        NOW,
        specs_for_action(stored),
    )


def _replay(initial, events) -> object:
    return fold(initial, [event_from_payload(item.payload) for item in events])


async def check_create_new_repeat_and_conflict(repo: EngineRepository) -> None:
    record, action, created = await _create(repo)
    assert created is True
    assert record.user_id == USER
    assert action.legs[0].status is LegStatus.PENDING
    again, same, created_again = await _create(repo)
    assert created_again is False
    assert again.request_fingerprint == FINGERPRINT
    assert same.legs[0].leg_id == action.legs[0].leg_id
    with pytest.raises(RequestIdConflict) as caught:
        other = _action()
        await repo.create_action(
            USER, other, RequestType.OPEN, "fp-other", NOW, specs_for_action(other)
        )
    assert caught.value.code == "request_id_conflict"


async def check_same_request_id_for_two_users(repo: EngineRepository) -> None:
    await _create(repo, user=USER)
    other_leg = pending_leg(leg_id=OTHER_LEG_ID)
    other_action = Action(request_id=REQUEST_ID, legs=(other_leg,))
    record, action, created = await repo.create_action(
        OTHER_USER,
        other_action,
        RequestType.OPEN,
        FINGERPRINT,
        NOW,
        specs_for_action(other_action),
    )
    assert created is True
    assert record.user_id == OTHER_USER
    assert action.legs[0].leg_id == OTHER_LEG_ID


async def check_create_atomicity(repo: EngineRepository) -> None:
    action = _action(pending_leg(), with_leg_id(pending_leg(), OTHER_LEG_ID))
    repo.arm_create_failure_on_leg(1)  # type: ignore[attr-defined]
    with pytest.raises(InjectedTestFailure, match="injected create failure"):
        await _create(repo, action)
    with pytest.raises(NotFound):
        await repo.get_action(USER, REQUEST_ID)
    with pytest.raises(NotFound):
        await repo.get_leg(USER, LEG_ID)
    with pytest.raises(NotFound):
        await repo.get_leg(USER, OTHER_LEG_ID)
    with pytest.raises(NotFound):
        await repo.get_order_spec(USER, LEG_ID)
    with pytest.raises(NotFound):
        await repo.get_order_specs(USER, REQUEST_ID)


async def check_get_action_user_scoping(repo: EngineRepository) -> None:
    await _create(repo, user=USER)
    with pytest.raises(NotFound) as caught:
        await repo.get_action(OTHER_USER, REQUEST_ID)
    assert caught.value.code == "not_found"
    record, action = await repo.get_action(USER, REQUEST_ID)
    assert record.user_id == USER
    assert action.request_id == REQUEST_ID


async def check_apply_event_normal_path(repo: EngineRepository) -> None:
    _, action, _ = await _create(repo)
    initial = action.legs[0]
    started = await repo.apply_event(
        LEG_ID,
        AttemptStarted(sequence=1, attempt_no=1, not_before_lookup_ms=50, claim_id="claim1"),
        NOW,
    )
    assert started.status is LegStatus.SENDING
    events = await repo.list_events(USER, LEG_ID)
    assert len(events) == 1
    assert events[0].sequence == 1
    assert events[0].resulting_status is LegStatus.SENDING
    stored = await repo.get_leg(USER, LEG_ID)
    assert stored == started
    assert _replay(initial, events) == stored


async def check_illegal_transition_stores_nothing(repo: EngineRepository) -> None:
    await _create(repo)
    with pytest.raises(IllegalTransition):
        await repo.apply_event(
            LEG_ID,
            AdapterRejected(sequence=1, attempt_no=1, reason="no"),
            NOW,
        )
    leg = await repo.get_leg(USER, LEG_ID)
    assert leg.status is LegStatus.PENDING
    assert await repo.list_events(USER, LEG_ID) == []


async def check_apply_atomicity_between_writes(repo: EngineRepository) -> None:
    await _create(repo)
    repo.arm_apply_failure_between_writes()  # type: ignore[attr-defined]
    with pytest.raises(InjectedTestFailure, match="injected apply failure"):
        await repo.apply_event(
            LEG_ID,
            AttemptStarted(sequence=1, attempt_no=1, not_before_lookup_ms=50, claim_id="claim1"),
            NOW,
        )
    leg = await repo.get_leg(USER, LEG_ID)
    assert leg.status is LegStatus.PENDING
    assert leg.version == 0
    assert await repo.list_events(USER, LEG_ID) == []


async def check_duplicate_sequence_identical_and_conflict(repo: EngineRepository) -> None:
    await _create(repo)
    event = AttemptStarted(sequence=1, attempt_no=1, not_before_lookup_ms=50, claim_id="claim1")
    first = await repo.apply_event(LEG_ID, event, NOW)
    again = await repo.apply_event(LEG_ID, event, NOW + 1)
    assert again == first
    assert len(await repo.list_events(USER, LEG_ID)) == 1
    with pytest.raises(EventConflict) as caught:
        await repo.apply_event(
            LEG_ID,
            AttemptStarted(sequence=1, attempt_no=1, not_before_lookup_ms=99, claim_id="claim1"),
            NOW,
        )
    assert caught.value.code == "event_conflict"
    assert (await repo.get_leg(USER, LEG_ID)).attempts[0].not_before_lookup_ms == 50


async def check_early_lookup_stores_no_row(repo: EngineRepository) -> None:
    await _create(repo)
    await repo.apply_event(
        LEG_ID,
        AttemptStarted(
            sequence=1, attempt_no=1, not_before_lookup_ms=100, claim_id="claim1"
        ),
        NOW,
    )
    await repo.apply_event(
        LEG_ID,
        AdapterUnclear(sequence=2, attempt_no=1, conclusive_after_ms=CONCLUSIVE),
        NOW,
    )
    before = await repo.get_leg(USER, LEG_ID)
    result = await repo.apply_event(
        LEG_ID, LookupNotFound(sequence=3, attempt_no=1, now_ms=NOW_EARLY), NOW
    )
    assert result == before
    events = await repo.list_events(USER, LEG_ID)
    assert [item.sequence for item in events] == [1, 2]


async def check_needs_review_is_stored(repo: EngineRepository) -> None:
    await _create(repo)
    await repo.apply_event(
        LEG_ID,
        AttemptStarted(
            sequence=1, attempt_no=1, not_before_lookup_ms=50, claim_id="claim1"
        ),
        NOW
    )
    review = await repo.apply_event(
        LEG_ID,
        AdapterPlaced(
            sequence=2,
            attempt_no=1,
            order_status=OrderStatus.FILLED,
            filled_quantity=Decimal("2"),
            exchange_order_id=ORDER_ID,
        ),
        NOW,
    )
    assert review.status is LegStatus.NEEDS_REVIEW
    events = await repo.list_events(USER, LEG_ID)
    assert events[-1].resulting_status is LegStatus.NEEDS_REVIEW


async def check_gap_and_out_of_order_refused(repo: EngineRepository) -> None:
    await _create(repo)
    await repo.apply_event(
        LEG_ID,
        AttemptStarted(
            sequence=1, attempt_no=1, not_before_lookup_ms=50, claim_id="claim1"
        ),
        NOW
    )
    with pytest.raises(IllegalTransition, match="gap"):
        await repo.apply_event(
            LEG_ID, AdapterRejected(sequence=3, attempt_no=1, reason="no"), NOW
        )
    await repo.apply_event(
        LEG_ID,
        AdapterPlaced(
            sequence=2,
            attempt_no=1,
            order_status=OrderStatus.OPEN,
            filled_quantity=Decimal("0"),
            exchange_order_id=ORDER_ID,
        ),
        NOW,
    )
    with pytest.raises(IllegalTransition, match="out of order"):
        await repo.apply_event(
            LEG_ID, AdapterRejected(sequence=1, attempt_no=1, reason="no"), NOW
        )
    assert [item.sequence for item in await repo.list_events(USER, LEG_ID)] == [1, 2]


async def check_replay_invariant_scripted(repo: EngineRepository) -> None:
    _, action, _ = await _create(repo)
    initial = action.legs[0]
    script = [
        AttemptStarted(sequence=1, attempt_no=1, not_before_lookup_ms=50, claim_id="claim1"),
        AdapterUnclear(sequence=2, attempt_no=1, conclusive_after_ms=CONCLUSIVE),
        LookupNotFound(sequence=3, attempt_no=1, now_ms=NOW_EARLY),
        LookupNotFound(sequence=3, attempt_no=1, now_ms=NOW_LATE),
        ResendRequested(sequence=4, attempt_no=1, now_ms=NOW_LATE),
        AttemptStarted(sequence=5, attempt_no=2, not_before_lookup_ms=50, claim_id="claim1"),
        AdapterPlaced(
            sequence=6,
            attempt_no=2,
            order_status=OrderStatus.OPEN,
            filled_quantity=Decimal("0"),
            exchange_order_id=ORDER_ID,
        ),
        FillUpdate(
            sequence=7,
            attempt_no=2,
            order_status=OrderStatus.FILLED,
            filled_quantity=Decimal("1"),
            exchange_order_id=ORDER_ID,
        ),
    ]
    for event in script:
        await repo.apply_event(LEG_ID, event, NOW)
        stored = await repo.get_leg(USER, LEG_ID)
        events = await repo.list_events(USER, LEG_ID)
        assert _replay(initial, events) == stored
        sequences = [item.sequence for item in events]
        assert sequences == list(range(1, len(sequences) + 1))
    assert (await repo.get_leg(USER, LEG_ID)).status is LegStatus.FILLED


async def check_concurrent_different_events_same_sequence(repo: EngineRepository) -> None:
    await _create(repo)
    first = AttemptStarted(sequence=1, attempt_no=1, not_before_lookup_ms=50, claim_id="claim1")
    second = AttemptStarted(sequence=1, attempt_no=1, not_before_lookup_ms=99, claim_id="claim1")
    results = await asyncio.gather(
        repo.apply_event(LEG_ID, first, NOW),
        repo.apply_event(LEG_ID, second, NOW),
        return_exceptions=True,
    )
    wins = [item for item in results if not isinstance(item, BaseException)]
    losses = [item for item in results if isinstance(item, BaseException)]
    assert len(wins) == 1
    assert len(losses) == 1
    assert isinstance(losses[0], (EventConflict, IllegalTransition))
    events = await repo.list_events(USER, LEG_ID)
    assert len(events) == 1
    stored = await repo.get_leg(USER, LEG_ID)
    assert stored.attempts[0].not_before_lookup_ms in {50, 99}


async def check_concurrent_identical_events(repo: EngineRepository) -> None:
    await _create(repo)
    event = AttemptStarted(sequence=1, attempt_no=1, not_before_lookup_ms=50, claim_id="claim1")
    first, second = await asyncio.gather(
        repo.apply_event(LEG_ID, event, NOW),
        repo.apply_event(LEG_ID, event, NOW),
    )
    assert first == second
    assert first.status is LegStatus.SENDING
    assert len(await repo.list_events(USER, LEG_ID)) == 1


async def _store_leg(
    repo: EngineRepository,
    *,
    user: str,
    request_id,
    leg_id,
) -> None:
    leg = pending_leg(request_id=request_id, leg_id=leg_id)
    action = Action(request_id=request_id, legs=(leg,))
    await repo.create_action(
        user,
        action,
        RequestType.OPEN,
        FINGERPRINT,
        NOW,
        specs_for_action(action),
    )


async def _drive_leg(repo: EngineRepository, leg_id, status: LegStatus) -> None:
    if status is LegStatus.PENDING:
        return
    if status is LegStatus.SKIPPED_INVALID:
        await repo.apply_event(
            leg_id, PreflightFailed(sequence=1, reason="too small"), NOW
        )
        return
    await repo.apply_event(
        leg_id,
        AttemptStarted(
            sequence=1, attempt_no=1, not_before_lookup_ms=50, claim_id="claim1"
        ),
        NOW,
    )
    if status is LegStatus.SENDING:
        return
    if status is LegStatus.REJECTED:
        await repo.apply_event(
            leg_id, AdapterRejected(sequence=2, attempt_no=1, reason="no"), NOW
        )
        return
    if status is LegStatus.FAILED_NOT_SENT:
        await repo.apply_event(
            leg_id, AdapterNotSent(sequence=2, attempt_no=1, reason="connect"), NOW
        )
        return
    if status is LegStatus.DONE:
        await repo.apply_event(leg_id, OperationDone(sequence=2, attempt_no=1), NOW)
        return
    if status is LegStatus.UNCLEAR:
        await repo.apply_event(
            leg_id,
            AdapterUnclear(sequence=2, attempt_no=1, conclusive_after_ms=CONCLUSIVE),
            NOW,
        )
        return
    if status is LegStatus.NOT_PLACED:
        await repo.apply_event(
            leg_id,
            AdapterUnclear(sequence=2, attempt_no=1, conclusive_after_ms=CONCLUSIVE),
            NOW,
        )
        await repo.apply_event(
            leg_id, LookupNotFound(sequence=3, attempt_no=1, now_ms=NOW_LATE), NOW
        )
        return
    placed = {
        LegStatus.OPEN: (OrderStatus.OPEN, Decimal("0")),
        LegStatus.PARTIALLY_FILLED: (OrderStatus.PARTIALLY_FILLED, Decimal("0.4")),
        LegStatus.FILLED: (OrderStatus.FILLED, Decimal("1")),
        LegStatus.CANCELLED: (OrderStatus.OPEN, Decimal("0")),
        LegStatus.NEEDS_REVIEW: (OrderStatus.OPEN, Decimal("0")),
    }[status]
    await repo.apply_event(
        leg_id,
        AdapterPlaced(
            sequence=2,
            attempt_no=1,
            order_status=placed[0],
            filled_quantity=placed[1],
            exchange_order_id=ORDER_ID,
        ),
        NOW,
    )
    if status is LegStatus.CANCELLED:
        await repo.apply_event(
            leg_id, CancelConfirmed(sequence=3, attempt_no=1), NOW
        )
    if status is LegStatus.NEEDS_REVIEW:
        await repo.apply_event(
            leg_id,
            FillUpdate(
                sequence=3,
                attempt_no=1,
                order_status=OrderStatus.FILLED,
                filled_quantity=Decimal("2"),
                exchange_order_id=ORDER_ID,
            ),
            NOW,
        )


async def check_tracking_empty_store(repo: EngineRepository) -> None:
    assert await repo.list_open_legs_for_tracking() == []


async def check_tracking_lists_only_resting_placed(repo: EngineRepository) -> None:
    listed_statuses = {LegStatus.OPEN, LegStatus.PARTIALLY_FILLED}
    expected_ids = []
    for index, status in enumerate(LegStatus):
        request_id = REQUEST_ID.__class__(int=1000 + index)
        leg_id = REQUEST_ID.__class__(int=2000 + index)
        await _store_leg(repo, user=USER, request_id=request_id, leg_id=leg_id)
        await _drive_leg(repo, leg_id, status)
        stored = await repo.get_leg(USER, leg_id)
        assert stored.status is status
        if status in listed_statuses:
            expected_ids.append(leg_id)
    found = await repo.list_open_legs_for_tracking()
    assert [item.leg.leg_id for item in found] == sorted(expected_ids)
    assert {item.leg.status for item in found} == listed_statuses
    for item in found:
        assert item.user_id == USER
        assert item.leg.attempts[-1].state is AttemptState.PLACED


async def check_tracking_returns_owner_and_follows_events(
    repo: EngineRepository,
) -> None:
    await _store_leg(repo, user=USER, request_id=REQUEST_ID, leg_id=LEG_ID)
    await _drive_leg(repo, LEG_ID, LegStatus.OPEN)
    other_request = OTHER_REQUEST_ID
    await _store_leg(
        repo, user=OTHER_USER, request_id=other_request, leg_id=OTHER_LEG_ID
    )
    await _drive_leg(repo, OTHER_LEG_ID, LegStatus.PARTIALLY_FILLED)
    found = {
        item.leg.leg_id: item for item in await repo.list_open_legs_for_tracking()
    }
    assert found[LEG_ID].user_id == USER
    assert found[LEG_ID].request_id == REQUEST_ID
    assert found[OTHER_LEG_ID].user_id == OTHER_USER
    assert found[OTHER_LEG_ID].request_id == other_request
    await repo.apply_event(
        LEG_ID,
        FillUpdate(
            sequence=3,
            attempt_no=1,
            order_status=OrderStatus.FILLED,
            filled_quantity=Decimal("1"),
            exchange_order_id=ORDER_ID,
        ),
        NOW,
    )
    await repo.apply_event(
        OTHER_LEG_ID, CancelConfirmed(sequence=3, attempt_no=1), NOW
    )
    assert await repo.list_open_legs_for_tracking() == []


async def check_inflight_open_legs_filters(repo: EngineRepository) -> None:
    counted = {LegStatus.SENDING, LegStatus.UNCLEAR, LegStatus.NEEDS_REVIEW}
    expected: set = set()
    for index, status in enumerate(LegStatus):
        request_id = REQUEST_ID.__class__(int=3000 + index)
        leg_id = REQUEST_ID.__class__(int=4000 + index)
        await _store_leg(repo, user=USER, request_id=request_id, leg_id=leg_id)
        await _drive_leg(repo, leg_id, status)
        stored = await repo.get_leg(USER, leg_id)
        assert stored.status is status
        if status in counted:
            expected.add(leg_id)
    other_user_request = REQUEST_ID.__class__(int=5001)
    other_user_leg = REQUEST_ID.__class__(int=5002)
    await _store_leg(
        repo, user=OTHER_USER, request_id=other_user_request, leg_id=other_user_leg
    )
    await _drive_leg(repo, other_user_leg, LegStatus.SENDING)
    expected.add(other_user_leg)
    other_account_request = REQUEST_ID.__class__(int=5003)
    other_account_leg = REQUEST_ID.__class__(int=5004)
    other_leg = Leg(
        request_id=other_account_request,
        leg_id=other_account_leg,
        account_ref="acct-2",
        exchange_code="hyperliquid",
        quantity=pending_leg().quantity,
        status=LegStatus.PENDING,
        filled_quantity=pending_leg().filled_quantity,
    )
    other_action = Action(request_id=other_account_request, legs=(other_leg,))
    await repo.create_action(
        USER,
        other_action,
        RequestType.OPEN,
        FINGERPRINT,
        NOW,
        specs_for_action(other_action),
    )
    await _drive_leg(repo, other_account_leg, LegStatus.SENDING)
    close_request = REQUEST_ID.__class__(int=5005)
    close_leg_id = REQUEST_ID.__class__(int=5006)
    close_leg = pending_leg(request_id=close_request, leg_id=close_leg_id)
    close_action = Action(request_id=close_request, legs=(close_leg,))
    await repo.create_action(
        USER,
        close_action,
        RequestType.CLOSE,
        FINGERPRINT,
        NOW,
        {close_leg_id: close_spec()},
    )
    await _drive_leg(repo, close_leg_id, LegStatus.SENDING)
    found = await repo.list_inflight_open_legs("hyperliquid", "acct-1")
    assert {item.leg.leg_id for item in found} == expected
    assert OTHER_USER in {item.user_id for item in found}
    assert all(item.spec.quantity == item.leg.quantity for item in found)
    assert await repo.list_inflight_open_legs("hyperliquid", "acct-2") != []
    assert [
        item.leg.leg_id
        for item in await repo.list_inflight_open_legs("hyperliquid", "acct-2")
    ] == [other_account_leg]


async def check_open_attempts_for_recovery(repo: EngineRepository) -> None:
    await _create(repo)
    await repo.apply_event(
        LEG_ID,
        AttemptStarted(
            sequence=1, attempt_no=1, not_before_lookup_ms=50, claim_id="claim1"
        ),
        NOW
    )
    open_attempts = await repo.list_open_attempts_for_recovery()
    assert len(open_attempts) == 1
    assert open_attempts[0].user_id == USER
    assert open_attempts[0].request_id == REQUEST_ID
    assert open_attempts[0].leg.attempts[-1].state is AttemptState.SENDING


async def check_read_user_scoping(repo: EngineRepository) -> None:
    await _create(repo, user=USER)
    started = await repo.apply_event(
        LEG_ID,
        AttemptStarted(
            sequence=1, attempt_no=1, not_before_lookup_ms=50, claim_id="claim1"
        ),
        NOW
    )
    assert started.status is LegStatus.SENDING
    assert (await repo.get_leg(USER, LEG_ID)).status is LegStatus.SENDING
    with pytest.raises(NotFound) as other_leg:
        await repo.get_leg(OTHER_USER, LEG_ID)
    with pytest.raises(NotFound) as other_events:
        await repo.list_events(OTHER_USER, LEG_ID)
    with pytest.raises(NotFound) as missing_leg:
        await repo.get_leg(USER, UNKNOWN_LEG_ID)
    with pytest.raises(NotFound) as missing_events:
        await repo.list_events(USER, UNKNOWN_LEG_ID)
    assert other_leg.value.code == "not_found"
    assert other_events.value.code == "not_found"
    assert missing_leg.value.code == "not_found"
    assert missing_events.value.code == "not_found"
    assert str(other_leg.value) == str(missing_leg.value)
    assert str(other_events.value) == str(missing_events.value)


async def check_create_refuses_non_fresh_legs(repo: EngineRepository) -> None:
    variants = (
        leg_in(LegStatus.FILLED),
        pending_leg().model_copy(
            update={"attempts": (attempt(1, AttemptState.REJECTED, reason="no"),)}
        ),
        pending_leg().model_copy(update={"version": 1}),
        pending_leg().model_copy(update={"last_sequence": 1}),
        pending_leg().model_copy(update={"filled_quantity": Decimal("0.4")}),
    )
    for leg in variants:
        with pytest.raises(InvalidNewAction) as caught:
            await _create(repo, _action(leg))
        assert caught.value.code == "invalid_new_action"
        with pytest.raises(NotFound):
            await repo.get_action(USER, REQUEST_ID)
        with pytest.raises(NotFound):
            await repo.get_leg(USER, LEG_ID)


async def check_create_refuses_reused_leg_id(repo: EngineRepository) -> None:
    await _create(repo)
    with pytest.raises(LegIdConflict) as caught:
        reused = Action(
            request_id=OTHER_REQUEST_ID,
            legs=(pending_leg(request_id=OTHER_REQUEST_ID),),
        )
        await repo.create_action(
            USER,
            reused,
            RequestType.OPEN,
            FINGERPRINT,
            NOW,
            specs_for_action(reused),
        )
    assert caught.value.code == "leg_id_conflict"
    with pytest.raises(NotFound):
        await repo.get_action(USER, OTHER_REQUEST_ID)
    stored = await repo.get_leg(USER, LEG_ID)
    assert stored.request_id == REQUEST_ID


async def check_recovery_returns_owner_for_two_users(repo: EngineRepository) -> None:
    await _create(repo, user=USER)
    await repo.apply_event(
        LEG_ID,
        AttemptStarted(
            sequence=1, attempt_no=1, not_before_lookup_ms=50, claim_id="claim1"
        ),
        NOW
    )
    other_leg = pending_leg(leg_id=OTHER_LEG_ID)
    other_action = Action(request_id=REQUEST_ID, legs=(other_leg,))
    await repo.create_action(
        OTHER_USER,
        other_action,
        RequestType.OPEN,
        FINGERPRINT,
        NOW,
        specs_for_action(other_action),
    )
    await repo.apply_event(
        OTHER_LEG_ID,
        AttemptStarted(
            sequence=1, attempt_no=1, not_before_lookup_ms=50, claim_id="claim1"
        ),
        NOW,
    )
    found = {
        item.leg.leg_id: item for item in await repo.list_open_attempts_for_recovery()
    }
    assert set(found) == {LEG_ID, OTHER_LEG_ID}
    assert found[LEG_ID].user_id == USER
    assert found[OTHER_LEG_ID].user_id == OTHER_USER
    assert found[LEG_ID].request_id == REQUEST_ID
    assert found[OTHER_LEG_ID].request_id == REQUEST_ID


async def check_repeat_create_with_non_fresh_leg_is_refused(repo: EngineRepository) -> None:
    await _create(repo)
    before_record, before_action = await repo.get_action(USER, REQUEST_ID)
    stale = pending_leg().model_copy(update={"version": 1})
    with pytest.raises(InvalidNewAction) as caught:
        stale_action = _action(stale)
        await repo.create_action(
            USER,
            stale_action,
            RequestType.OPEN,
            FINGERPRINT,
            NOW,
            specs_for_action(stale_action),
        )
    assert caught.value.code == "invalid_new_action"
    record, action = await repo.get_action(USER, REQUEST_ID)
    assert record == before_record
    assert action == before_action
    stored = await repo.get_leg(USER, LEG_ID)
    assert stored.status is LegStatus.PENDING
    assert stored.version == 0
    assert await repo.list_events(USER, LEG_ID) == []


async def check_attempt_started_claim_id_conflict_and_noop(repo: EngineRepository) -> None:
    await _create(repo)
    first = AttemptStarted(
        sequence=1, attempt_no=1, not_before_lookup_ms=50, claim_id="claim-a"
    )
    started = await repo.apply_event(LEG_ID, first, NOW)
    again = await repo.apply_event(LEG_ID, first, NOW + 1)
    assert again == started
    assert len(await repo.list_events(USER, LEG_ID)) == 1
    with pytest.raises(EventConflict) as caught:
        await repo.apply_event(
            LEG_ID,
            AttemptStarted(
                sequence=1, attempt_no=1, not_before_lookup_ms=50, claim_id="claim-b"
            ),
            NOW,
        )
    assert caught.value.code == "event_conflict"
    stored = await repo.get_leg(USER, LEG_ID)
    assert stored == started
    assert len(await repo.list_events(USER, LEG_ID)) == 1


async def check_create_stores_and_reads_specs(repo: EngineRepository) -> None:
    action = _action(pending_leg(), with_leg_id(pending_leg(), OTHER_LEG_ID))
    specs = {
        LEG_ID: default_spec(),
        OTHER_LEG_ID: default_spec(limit_price=Decimal("13.5")),
    }
    await repo.create_action(USER, action, RequestType.OPEN, FINGERPRINT, NOW, specs)
    assert await repo.get_order_spec(USER, LEG_ID) == specs[LEG_ID]
    assert await repo.get_order_spec(USER, OTHER_LEG_ID) == specs[OTHER_LEG_ID]
    assert await repo.get_order_specs(USER, REQUEST_ID) == specs


async def check_create_refuses_missing_or_extra_specs(repo: EngineRepository) -> None:
    action = _action()
    with pytest.raises(InvalidNewAction) as missing:
        await repo.create_action(USER, action, RequestType.OPEN, FINGERPRINT, NOW, {})
    assert missing.value.code == "invalid_new_action"
    extra = {LEG_ID: default_spec(), OTHER_LEG_ID: default_spec()}
    with pytest.raises(InvalidNewAction) as extra_caught:
        await repo.create_action(USER, action, RequestType.OPEN, FINGERPRINT, NOW, extra)
    assert extra_caught.value.code == "invalid_new_action"
    other_action_spec = {OTHER_LEG_ID: default_spec()}
    with pytest.raises(InvalidNewAction) as wrong:
        await repo.create_action(
            USER, action, RequestType.OPEN, FINGERPRINT, NOW, other_action_spec
        )
    assert wrong.value.code == "invalid_new_action"
    with pytest.raises(NotFound):
        await repo.get_action(USER, REQUEST_ID)
    with pytest.raises(NotFound):
        await repo.get_leg(USER, LEG_ID)
    with pytest.raises(NotFound):
        await repo.get_order_spec(USER, LEG_ID)


async def check_create_atomicity_after_specs(repo: EngineRepository) -> None:
    action = _action(pending_leg(), with_leg_id(pending_leg(), OTHER_LEG_ID))
    repo.arm_create_failure_after_specs()  # type: ignore[attr-defined]
    with pytest.raises(InjectedTestFailure, match="injected create failure"):
        await _create(repo, action)
    with pytest.raises(NotFound):
        await repo.get_action(USER, REQUEST_ID)
    with pytest.raises(NotFound):
        await repo.get_leg(USER, LEG_ID)
    with pytest.raises(NotFound):
        await repo.get_leg(USER, OTHER_LEG_ID)
    with pytest.raises(NotFound):
        await repo.get_order_spec(USER, LEG_ID)
    with pytest.raises(NotFound):
        await repo.get_order_specs(USER, REQUEST_ID)


async def check_order_spec_user_scoping(repo: EngineRepository) -> None:
    await _create(repo, user=USER)
    with pytest.raises(NotFound) as spec_caught:
        await repo.get_order_spec(OTHER_USER, LEG_ID)
    assert spec_caught.value.code == "not_found"
    with pytest.raises(NotFound) as specs_caught:
        await repo.get_order_specs(OTHER_USER, REQUEST_ID)
    assert specs_caught.value.code == "not_found"
    with pytest.raises(NotFound):
        await repo.get_order_spec(USER, UNKNOWN_LEG_ID)
    with pytest.raises(NotFound):
        await repo.get_order_specs(USER, OTHER_REQUEST_ID)
    assert await repo.get_order_spec(USER, LEG_ID) == default_spec()


async def check_repeat_create_ignores_new_specs(repo: EngineRepository) -> None:
    original = default_spec()
    await repo.create_action(
        USER, _action(), RequestType.OPEN, FINGERPRINT, NOW, {LEG_ID: original}
    )
    repeat_leg_id = uuid4()
    repeat_action = Action(
        request_id=REQUEST_ID,
        legs=(pending_leg(leg_id=repeat_leg_id),),
    )
    changed = default_spec(limit_price=Decimal("99"))
    record, action, created = await repo.create_action(
        USER,
        repeat_action,
        RequestType.OPEN,
        FINGERPRINT,
        NOW,
        {repeat_leg_id: changed},
    )
    assert created is False
    assert record.request_fingerprint == FINGERPRINT
    assert action.legs[0].leg_id == LEG_ID
    assert await repo.get_order_spec(USER, LEG_ID) == original
    assert await repo.get_order_specs(USER, REQUEST_ID) == {LEG_ID: original}
    with pytest.raises(NotFound):
        await repo.get_leg(USER, repeat_leg_id)
    with pytest.raises(NotFound):
        await repo.get_order_spec(USER, repeat_leg_id)


async def check_malformed_repeat_is_refused(repo: EngineRepository) -> None:
    await _create(repo)
    before_record, before_action = await repo.get_action(USER, REQUEST_ID)
    original = await repo.get_order_spec(USER, LEG_ID)
    repeat_leg_id = uuid4()
    repeat_action = Action(
        request_id=REQUEST_ID,
        legs=(pending_leg(leg_id=repeat_leg_id),),
    )
    with pytest.raises(InvalidNewAction) as missing:
        await repo.create_action(
            USER, repeat_action, RequestType.OPEN, FINGERPRINT, NOW, {}
        )
    assert missing.value.code == "invalid_new_action"
    with pytest.raises(InvalidNewAction) as extra:
        await repo.create_action(
            USER,
            repeat_action,
            RequestType.OPEN,
            FINGERPRINT,
            NOW,
            {repeat_leg_id: default_spec(), LEG_ID: default_spec()},
        )
    assert extra.value.code == "invalid_new_action"
    record, action = await repo.get_action(USER, REQUEST_ID)
    assert record == before_record
    assert action == before_action
    assert await repo.get_order_spec(USER, LEG_ID) == original


async def _assert_nothing_stored(repo: EngineRepository, *leg_ids) -> None:
    with pytest.raises(NotFound):
        await repo.get_action(USER, REQUEST_ID)
    with pytest.raises(NotFound):
        await repo.get_order_specs(USER, REQUEST_ID)
    for leg_id in leg_ids or (LEG_ID,):
        with pytest.raises(NotFound):
            await repo.get_leg(USER, leg_id)
        with pytest.raises(NotFound):
            await repo.get_order_spec(USER, leg_id)


async def check_create_refuses_spec_quantity_mismatch(repo: EngineRepository) -> None:
    action = _action()
    with pytest.raises(InvalidNewAction) as caught:
        await repo.create_action(
            USER,
            action,
            RequestType.OPEN,
            FINGERPRINT,
            NOW,
            {LEG_ID: default_spec(quantity=Decimal("2"))},
        )
    assert caught.value.code == "invalid_new_action"
    await _assert_nothing_stored(repo, LEG_ID)


async def check_create_refuses_spec_exchange_mismatch(repo: EngineRepository) -> None:
    action = _action()
    with pytest.raises(InvalidNewAction) as caught:
        await repo.create_action(
            USER,
            action,
            RequestType.OPEN,
            FINGERPRINT,
            NOW,
            {LEG_ID: default_spec(exchange_code="other")},
        )
    assert caught.value.code == "invalid_new_action"
    await _assert_nothing_stored(repo, LEG_ID)


async def check_create_refuses_one_mismatching_spec_among_legs(
    repo: EngineRepository,
) -> None:
    action = _action(pending_leg(), with_leg_id(pending_leg(), OTHER_LEG_ID))
    specs = {
        LEG_ID: default_spec(),
        OTHER_LEG_ID: default_spec(quantity=Decimal("2")),
    }
    with pytest.raises(InvalidNewAction) as caught:
        await repo.create_action(USER, action, RequestType.OPEN, FINGERPRINT, NOW, specs)
    assert caught.value.code == "invalid_new_action"
    await _assert_nothing_stored(repo, LEG_ID, OTHER_LEG_ID)


async def check_repeat_create_with_mismatching_spec_is_refused(
    repo: EngineRepository,
) -> None:
    await _create(repo)
    before_record, before_action = await repo.get_action(USER, REQUEST_ID)
    original = await repo.get_order_spec(USER, LEG_ID)
    repeat_leg_id = uuid4()
    repeat_action = Action(
        request_id=REQUEST_ID,
        legs=(pending_leg(leg_id=repeat_leg_id),),
    )
    with pytest.raises(InvalidNewAction) as caught:
        await repo.create_action(
            USER,
            repeat_action,
            RequestType.OPEN,
            FINGERPRINT,
            NOW,
            {repeat_leg_id: default_spec(quantity=Decimal("2"))},
        )
    assert caught.value.code == "invalid_new_action"
    record, action = await repo.get_action(USER, REQUEST_ID)
    assert record == before_record
    assert action == before_action
    assert await repo.get_order_spec(USER, LEG_ID) == original
    with pytest.raises(NotFound):
        await repo.get_leg(USER, repeat_leg_id)


async def check_create_stores_and_reads_typed_specs(repo: EngineRepository) -> None:
    cases = (
        (RequestType.OPEN, default_spec()),
        (RequestType.CANCEL, cancel_spec()),
        (RequestType.CANCEL_ALL, cancel_all_spec(instrument=False)),
        (RequestType.SET_LEVERAGE, leverage_spec()),
    )
    for kind, spec in cases:
        request_id = uuid4()
        leg_id = uuid4()
        action = Action(
            request_id=request_id,
            legs=(pending_leg(request_id=request_id, leg_id=leg_id),),
        )
        await repo.create_action(USER, action, kind, FINGERPRINT, NOW, {leg_id: spec})
        assert await repo.get_leg_spec(USER, leg_id) == spec
        assert await repo.get_leg_specs(USER, request_id) == {leg_id: spec}
        if kind is RequestType.OPEN:
            assert await repo.get_order_spec(USER, leg_id) == spec
        else:
            with pytest.raises(NotFound):
                await repo.get_order_spec(USER, leg_id)
            with pytest.raises(NotFound):
                await repo.get_order_specs(USER, request_id)


async def check_leg_spec_user_scoping(repo: EngineRepository) -> None:
    await repo.create_action(
        USER,
        _action(),
        RequestType.CANCEL,
        FINGERPRINT,
        NOW,
        {LEG_ID: cancel_spec()},
    )
    with pytest.raises(NotFound) as spec_caught:
        await repo.get_leg_spec(OTHER_USER, LEG_ID)
    assert spec_caught.value.code == "not_found"
    with pytest.raises(NotFound) as specs_caught:
        await repo.get_leg_specs(OTHER_USER, REQUEST_ID)
    assert specs_caught.value.code == "not_found"
    with pytest.raises(NotFound):
        await repo.get_leg_spec(USER, UNKNOWN_LEG_ID)
    with pytest.raises(NotFound):
        await repo.get_leg_specs(USER, OTHER_REQUEST_ID)
    assert await repo.get_leg_spec(USER, LEG_ID) == cancel_spec()


async def check_get_order_spec_refuses_a_non_order_spec(repo: EngineRepository) -> None:
    await repo.create_action(
        USER,
        _action(),
        RequestType.SET_LEVERAGE,
        FINGERPRINT,
        NOW,
        {LEG_ID: leverage_spec()},
    )
    with pytest.raises(NotFound) as caught:
        await repo.get_order_spec(USER, LEG_ID)
    assert caught.value.code == "not_found"
    with pytest.raises(NotFound):
        await repo.get_order_specs(USER, REQUEST_ID)
    assert await repo.get_leg_spec(USER, LEG_ID) == leverage_spec()


async def _store_action(
    repo: EngineRepository,
    *,
    user: str,
    request_id: UUID,
    leg_id: UUID,
    now_ms: int,
    kind: RequestType = RequestType.OPEN,
) -> None:
    action = Action(
        request_id=request_id,
        legs=(pending_leg(request_id=request_id, leg_id=leg_id),),
    )
    spec = close_spec() if kind is RequestType.CLOSE else None
    await repo.create_action(
        user,
        action,
        kind,
        FINGERPRINT,
        now_ms,
        specs_for_action(action, spec),
    )


async def check_pending_open_actions(repo: EngineRepository) -> None:
    older = UUID("00000000-0000-4000-8000-000000000001")
    newer = UUID("00000000-0000-4000-8000-000000000002")
    same_time = UUID("00000000-0000-4000-8000-000000000003")
    closed = UUID("00000000-0000-4000-8000-000000000004")
    other_kind = UUID("00000000-0000-4000-8000-000000000005")
    other_user = UUID("00000000-0000-4000-8000-000000000006")
    await _store_action(
        repo, user=USER, request_id=newer, leg_id=uuid4(), now_ms=2_000
    )
    await _store_action(
        repo, user=USER, request_id=older, leg_id=uuid4(), now_ms=1_000
    )
    await _store_action(
        repo, user=USER, request_id=same_time, leg_id=uuid4(), now_ms=1_000
    )
    await _store_action(
        repo, user=USER, request_id=closed, leg_id=OTHER_LEG_ID, now_ms=500
    )
    await repo.apply_event(
        OTHER_LEG_ID, PreflightFailed(sequence=1, reason="bad"), NOW
    )
    await _store_action(
        repo,
        user=USER,
        request_id=other_kind,
        leg_id=uuid4(),
        now_ms=100,
        kind=RequestType.CLOSE,
    )
    await _store_action(
        repo, user=OTHER_USER, request_id=other_user, leg_id=uuid4(), now_ms=1_500
    )

    listed = await repo.list_pending_open_actions(10)
    assert [item.request_id for item in listed] == [older, same_time, other_user, newer]
    assert [item.user_id for item in listed] == [USER, USER, OTHER_USER, USER]
    assert listed[0].created_ms == 1_000
    assert repr(listed[0]) == "PendingActionRef()"
    assert str(listed[0]) == "PendingActionRef()"
    limited = await repo.list_pending_open_actions(2)
    assert [item.request_id for item in limited] == [older, same_time]
    with pytest.raises(ValueError, match="^limit is invalid$"):
        await repo.list_pending_open_actions(0)
    with pytest.raises(ValueError, match="^limit is invalid$"):
        await repo.list_pending_open_actions(201)


CONTRACT_CHECKS = (
    check_create_new_repeat_and_conflict,
    check_same_request_id_for_two_users,
    check_create_atomicity,
    check_get_action_user_scoping,
    check_apply_event_normal_path,
    check_illegal_transition_stores_nothing,
    check_apply_atomicity_between_writes,
    check_duplicate_sequence_identical_and_conflict,
    check_early_lookup_stores_no_row,
    check_needs_review_is_stored,
    check_gap_and_out_of_order_refused,
    check_replay_invariant_scripted,
    check_concurrent_different_events_same_sequence,
    check_concurrent_identical_events,
    check_open_attempts_for_recovery,
    check_tracking_empty_store,
    check_tracking_lists_only_resting_placed,
    check_tracking_returns_owner_and_follows_events,
    check_inflight_open_legs_filters,
    check_read_user_scoping,
    check_create_refuses_non_fresh_legs,
    check_create_refuses_reused_leg_id,
    check_recovery_returns_owner_for_two_users,
    check_repeat_create_with_non_fresh_leg_is_refused,
    check_attempt_started_claim_id_conflict_and_noop,
    check_create_stores_and_reads_specs,
    check_create_refuses_missing_or_extra_specs,
    check_create_atomicity_after_specs,
    check_order_spec_user_scoping,
    check_repeat_create_ignores_new_specs,
    check_malformed_repeat_is_refused,
    check_create_refuses_spec_quantity_mismatch,
    check_create_refuses_spec_exchange_mismatch,
    check_create_refuses_one_mismatching_spec_among_legs,
    check_repeat_create_with_mismatching_spec_is_refused,
    check_create_stores_and_reads_typed_specs,
    check_leg_spec_user_scoping,
    check_get_order_spec_refuses_a_non_order_spec,
    check_pending_open_actions,
)


_KINDS = (
    "start",
    "placed",
    "rejected",
    "not_sent",
    "unclear",
    "found",
    "not_found",
    "lookup_rejected",
    "fill",
    "cancel",
    "resend",
    "preflight",
    "manual",
)


def _event(kind: str, sequence: int, attempt_no: int, filled: Decimal, now_ms: int):
    if kind == "preflight":
        return PreflightFailed(sequence=sequence, reason="bad")
    if kind == "start":
        return AttemptStarted(
            sequence=sequence,
            attempt_no=max(attempt_no, 1),
            not_before_lookup_ms=10,
            claim_id="claim1",
        )
    if kind == "placed":
        status = OrderStatus.OPEN if filled == 0 else OrderStatus.PARTIALLY_FILLED
        if filled == Decimal("1"):
            status = OrderStatus.FILLED
        return AdapterPlaced(
            sequence=sequence,
            attempt_no=max(attempt_no, 1),
            order_status=status,
            filled_quantity=filled,
            exchange_order_id=ORDER_ID,
        )
    if kind == "rejected":
        return AdapterRejected(sequence=sequence, attempt_no=max(attempt_no, 1), reason="no")
    if kind == "not_sent":
        return AdapterNotSent(
            sequence=sequence, attempt_no=max(attempt_no, 1), reason="connect"
        )
    if kind == "unclear":
        return AdapterUnclear(
            sequence=sequence, attempt_no=max(attempt_no, 1), conclusive_after_ms=50
        )
    if kind == "found":
        status = OrderStatus.OPEN if filled == 0 else OrderStatus.PARTIALLY_FILLED
        if filled == Decimal("1"):
            status = OrderStatus.FILLED
        return LookupFound(
            sequence=sequence,
            attempt_no=max(attempt_no, 1),
            order_status=status,
            filled_quantity=filled,
            exchange_order_id=ORDER_ID,
        )
    if kind == "not_found":
        return LookupNotFound(sequence=sequence, attempt_no=max(attempt_no, 1), now_ms=now_ms)
    if kind == "lookup_rejected":
        return LookupRejected(
            sequence=sequence, attempt_no=max(attempt_no, 1), reason="no"
        )
    if kind == "fill":
        status = OrderStatus.OPEN if filled == 0 else OrderStatus.PARTIALLY_FILLED
        if filled == Decimal("1"):
            status = OrderStatus.FILLED
        return FillUpdate(
            sequence=sequence,
            attempt_no=max(attempt_no, 1),
            order_status=status,
            filled_quantity=filled,
            exchange_order_id=ORDER_ID,
        )
    if kind == "cancel":
        return CancelConfirmed(sequence=sequence, attempt_no=max(attempt_no, 1))
    if kind == "manual":
        return ManualResolved(
            sequence=sequence,
            resolution=ManualResolution.CANCELLED,
            filled_quantity=Decimal("0"),
            note="checked",
            actor="op1",
            actor_kind=ActorKind.OPERATOR,
        )
    return ResendRequested(sequence=sequence, attempt_no=max(attempt_no, 1), now_ms=now_ms)


def check_random_sequences_match_fold(repo_factory, max_examples: int = 100) -> None:
    @given(
        kinds=st.lists(st.sampled_from(_KINDS), min_size=1, max_size=12),
        fills=st.lists(
            st.sampled_from([Decimal("0"), Decimal("0.4"), Decimal("1")]),
            min_size=12,
            max_size=12,
        ),
        times=st.lists(st.integers(min_value=0, max_value=80), min_size=12, max_size=12),
    )
    @settings(max_examples=max_examples, deadline=None)
    def _inner(kinds: list[str], fills: list[Decimal], times: list[int]) -> None:
        asyncio.run(_run_random(repo_factory, kinds, fills, times))

    _inner()


async def _run_random(repo_factory, kinds, fills, times) -> None:
    repo = repo_factory()
    _, action, _ = await _create(repo)
    initial = action.legs[0]
    leg = initial
    for index, kind in enumerate(kinds):
        event = _event(
            kind,
            leg.last_sequence + 1,
            len(leg.attempts) + (1 if kind == "start" else 0),
            fills[index],
            times[index],
        )
        try:
            leg = await repo.apply_event(LEG_ID, event, NOW)
        except (IllegalTransition, EventConflict):
            continue
        stored = await repo.get_leg(USER, LEG_ID)
        events = await repo.list_events(USER, LEG_ID)
        assert stored == leg
        assert _replay(initial, events) == stored
        sequences = [item.sequence for item in events]
        assert sequences == list(range(1, len(sequences) + 1))
