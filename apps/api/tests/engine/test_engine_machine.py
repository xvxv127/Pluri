from decimal import Decimal

import pytest
from tests.engine.helpers import (
    CONCLUSIVE,
    LEG_ID,
    NOW_EARLY,
    NOW_LATE,
    ORDER_ID,
    QUANTITY,
    REQUEST_ID,
    last_attempt_no,
    leg_in,
    next_seq,
    pending_leg,
    sample_event,
)

from pluri_api.domain.enums import OrderStatus
from pluri_api.domain.ids import derive_client_order_id
from pluri_api.engine.enums import ActorKind, AttemptState, LegStatus, ManualResolution
from pluri_api.engine.machine import IllegalTransition, apply, can_resend, can_send, fold
from pluri_api.engine.models import (
    AdapterNotSent,
    AdapterPlaced,
    AdapterRejected,
    AdapterUnclear,
    AttemptStarted,
    CancelConfirmed,
    FillUpdate,
    LookupFound,
    LookupNotFound,
    LookupRejected,
    ManualResolved,
    OperationDone,
    OperationNotApplied,
    PreflightFailed,
    ResendRequested,
)

EVENT_TYPES = (
    PreflightFailed,
    AttemptStarted,
    AdapterPlaced,
    AdapterRejected,
    AdapterNotSent,
    AdapterUnclear,
    LookupFound,
    LookupNotFound,
    LookupRejected,
    FillUpdate,
    CancelConfirmed,
    ResendRequested,
    OperationDone,
    OperationNotApplied,
    ManualResolved,
)

# Documented outcome of the representative event for each (status, event type).
# "illegal" means IllegalTransition. A LegStatus means that resulting status.
# Absorbing statuses keep their own status.
_ABSORB = {
    LegStatus.FILLED,
    LegStatus.CANCELLED,
    LegStatus.SKIPPED_INVALID,
    LegStatus.NEEDS_REVIEW,
    LegStatus.DONE,
}
_CONTRADICTION_EVENTS = {AdapterPlaced, LookupFound, FillUpdate}
_CONTRADICTION_STATUSES = {
    LegStatus.REJECTED,
    LegStatus.NOT_PLACED,
    LegStatus.FAILED_NOT_SENT,
}


def _expected(status: LegStatus, event_type: type) -> LegStatus | str:
    if status is LegStatus.NEEDS_REVIEW:
        if event_type is ResendRequested:
            return "illegal"
        if event_type is ManualResolved:
            return LegStatus.FILLED
        return status
    if status is LegStatus.SKIPPED_INVALID:
        if event_type in {FillUpdate, AdapterPlaced, LookupFound}:
            return LegStatus.NEEDS_REVIEW
        if event_type is CancelConfirmed:
            return status
        return "illegal"
    if status is LegStatus.FILLED:
        if event_type is FillUpdate:
            return status
        if event_type in {AdapterPlaced, LookupFound}:
            return LegStatus.NEEDS_REVIEW
        if event_type is CancelConfirmed:
            return status
        return "illegal"
    if status is LegStatus.DONE:
        if event_type is FillUpdate:
            return status
        if event_type in {AdapterPlaced, LookupFound, CancelConfirmed}:
            return status
        return "illegal"
    if status is LegStatus.CANCELLED:
        if event_type is FillUpdate:
            return LegStatus.NEEDS_REVIEW
        if event_type in {CancelConfirmed, AdapterPlaced, LookupFound}:
            return status
        return "illegal"
    if status is LegStatus.PENDING and event_type in _CONTRADICTION_EVENTS:
        return LegStatus.NEEDS_REVIEW
    if status in _CONTRADICTION_STATUSES and event_type in _CONTRADICTION_EVENTS:
        return LegStatus.NEEDS_REVIEW
    table: dict[tuple[LegStatus, type], LegStatus] = {
        (LegStatus.PENDING, PreflightFailed): LegStatus.SKIPPED_INVALID,
        (LegStatus.PENDING, AttemptStarted): LegStatus.SENDING,
        (LegStatus.SENDING, AdapterPlaced): LegStatus.OPEN,
        (LegStatus.SENDING, AdapterRejected): LegStatus.REJECTED,
        (LegStatus.SENDING, AdapterNotSent): LegStatus.FAILED_NOT_SENT,
        (LegStatus.SENDING, AdapterUnclear): LegStatus.UNCLEAR,
        (LegStatus.SENDING, OperationDone): LegStatus.DONE,
        (LegStatus.UNCLEAR, OperationDone): LegStatus.DONE,
        (LegStatus.UNCLEAR, OperationNotApplied): LegStatus.NOT_PLACED,
        (LegStatus.UNCLEAR, LookupFound): LegStatus.OPEN,
        (LegStatus.UNCLEAR, LookupNotFound): LegStatus.NOT_PLACED,
        (LegStatus.UNCLEAR, LookupRejected): LegStatus.REJECTED,
        (LegStatus.UNCLEAR, ManualResolved): LegStatus.FILLED,
        (LegStatus.OPEN, FillUpdate): LegStatus.PARTIALLY_FILLED,
        (LegStatus.OPEN, CancelConfirmed): LegStatus.CANCELLED,
        (LegStatus.PARTIALLY_FILLED, FillUpdate): LegStatus.FILLED,
        (LegStatus.PARTIALLY_FILLED, CancelConfirmed): LegStatus.CANCELLED,
        (LegStatus.REJECTED, ResendRequested): LegStatus.PENDING,
        (LegStatus.NOT_PLACED, ResendRequested): LegStatus.PENDING,
        (LegStatus.FAILED_NOT_SENT, ResendRequested): LegStatus.PENDING,
    }
    return table.get((status, event_type), "illegal")


@pytest.mark.parametrize("status", list(LegStatus))
@pytest.mark.parametrize("event_type", EVENT_TYPES)
def test_every_status_and_event_type_pair(status: LegStatus, event_type: type) -> None:
    leg = leg_in(status)
    event = sample_event(leg, event_type)
    expected = _expected(status, event_type)
    if expected == "illegal":
        with pytest.raises(IllegalTransition):
            apply(leg, event)  # type: ignore[arg-type]
        return
    result = apply(leg, event)  # type: ignore[arg-type]
    assert result.status is expected
    if status in _ABSORB and event_type is not ManualResolved:
        assert result.filled_quantity == leg.filled_quantity
        assert result.attempts == leg.attempts


def test_pending_attempt_started_creates_attempt_one() -> None:
    leg = pending_leg()
    started = apply(
        leg,
        AttemptStarted(
            sequence=1, attempt_no=1, not_before_lookup_ms=50, claim_id="claim1"
        ),
    )
    assert started.status is LegStatus.SENDING
    assert started.version == 1
    assert len(started.attempts) == 1
    assert started.attempts[0].attempt_no == 1
    assert started.attempts[0].state is AttemptState.SENDING
    assert started.attempts[0].client_order_id == derive_client_order_id(
        REQUEST_ID, LEG_ID, 1
    )


def test_pending_preflight_failed_skips() -> None:
    result = apply(pending_leg(), PreflightFailed(sequence=1, reason="too small"))
    assert result.status is LegStatus.SKIPPED_INVALID
    assert result.attempts == ()


@pytest.mark.parametrize(
    ("order_status", "filled", "leg_status"),
    [
        (OrderStatus.OPEN, "0", LegStatus.OPEN),
        (OrderStatus.PARTIALLY_FILLED, "0.4", LegStatus.PARTIALLY_FILLED),
        (OrderStatus.FILLED, "1", LegStatus.FILLED),
        (OrderStatus.CANCELLED, "0.2", LegStatus.CANCELLED),
    ],
)
def test_sending_adapter_placed_follows_order_status(
    order_status: OrderStatus, filled: str, leg_status: LegStatus
) -> None:
    started = leg_in(LegStatus.SENDING)
    result = apply(
        started,
        AdapterPlaced(
            sequence=2,
            attempt_no=1,
            order_status=order_status,
            filled_quantity=Decimal(filled),
            exchange_order_id=ORDER_ID,
        ),
    )
    assert result.status is leg_status
    assert result.attempts[0].state is AttemptState.PLACED
    assert result.filled_quantity == Decimal(filled)


def test_unclear_lookup_before_conclusive_is_noop() -> None:
    unclear = leg_in(LegStatus.UNCLEAR)
    result = apply(
        unclear, LookupNotFound(sequence=3, attempt_no=1, now_ms=NOW_EARLY)
    )
    assert result is unclear
    assert result.version == unclear.version
    assert result.last_sequence == unclear.last_sequence
    assert result.status is LegStatus.UNCLEAR


def test_unclear_lookup_at_conclusive_is_not_placed() -> None:
    unclear = leg_in(LegStatus.UNCLEAR)
    result = apply(
        unclear, LookupNotFound(sequence=3, attempt_no=1, now_ms=CONCLUSIVE)
    )
    assert result.status is LegStatus.NOT_PLACED
    assert result.attempts[0].state is AttemptState.NOT_PLACED


def test_unclear_lookup_rejected_is_rejected_and_resendable() -> None:
    unclear = leg_in(LegStatus.UNCLEAR)
    result = apply(
        unclear, LookupRejected(sequence=3, attempt_no=1, reason="RejectedOnLookup")
    )
    assert result.status is LegStatus.REJECTED
    assert result.attempts[0].state is AttemptState.REJECTED
    assert result.attempts[0].reason == "RejectedOnLookup"
    assert can_resend(result)


def test_lookup_rejected_is_illegal_unless_unclear_last_attempt() -> None:
    started = leg_in(LegStatus.SENDING)
    with pytest.raises(IllegalTransition):
        apply(started, LookupRejected(sequence=2, attempt_no=1, reason="no"))
    unclear = leg_in(LegStatus.UNCLEAR)
    with pytest.raises(IllegalTransition):
        apply(unclear, LookupRejected(sequence=3, attempt_no=2, reason="no"))


def test_lookup_rejected_mirrors_lookup_not_found_on_absorbing_statuses() -> None:
    for status in (
        LegStatus.FILLED,
        LegStatus.CANCELLED,
        LegStatus.SKIPPED_INVALID,
    ):
        leg = leg_in(status)
        with pytest.raises(IllegalTransition):
            apply(leg, LookupRejected(sequence=next_seq(leg), attempt_no=1, reason="no"))
        with pytest.raises(IllegalTransition):
            apply(
                leg,
                LookupNotFound(
                    sequence=next_seq(leg), attempt_no=1, now_ms=NOW_LATE
                ),
            )
    review = leg_in(LegStatus.NEEDS_REVIEW)
    absorbed = apply(
        review, LookupRejected(sequence=next_seq(review), attempt_no=1, reason="no")
    )
    assert absorbed.status is LegStatus.NEEDS_REVIEW
    assert absorbed.attempts == review.attempts
    absorbed_missing = apply(
        review,
        LookupNotFound(sequence=next_seq(review), attempt_no=1, now_ms=NOW_LATE),
    )
    assert absorbed_missing.status is LegStatus.NEEDS_REVIEW


def test_unclear_is_moved_only_by_lookup() -> None:
    unclear = leg_in(LegStatus.UNCLEAR)
    for event_type in EVENT_TYPES:
        if event_type in {
            LookupFound,
            LookupNotFound,
            LookupRejected,
            ManualResolved,
            OperationDone,
            OperationNotApplied,
        }:
            continue
        with pytest.raises(IllegalTransition):
            apply(unclear, sample_event(unclear, event_type))  # type: ignore[arg-type]


def test_fill_update_never_decreases_and_never_exceeds() -> None:
    opened = leg_in(LegStatus.OPEN)
    partial = apply(
        opened,
        FillUpdate(
            sequence=3,
            attempt_no=1,
            order_status=OrderStatus.PARTIALLY_FILLED,
            filled_quantity=Decimal("0.4"),
            exchange_order_id=ORDER_ID,
        ),
    )
    assert partial.filled_quantity == Decimal("0.4")
    lowered = apply(
        partial,
        FillUpdate(
            sequence=4,
            attempt_no=1,
            order_status=OrderStatus.PARTIALLY_FILLED,
            filled_quantity=Decimal("0.2"),
            exchange_order_id=ORDER_ID,
        ),
    )
    assert lowered.status is LegStatus.NEEDS_REVIEW
    assert lowered.filled_quantity == Decimal("0.4")
    over = apply(
        partial,
        FillUpdate(
            sequence=4,
            attempt_no=1,
            order_status=OrderStatus.FILLED,
            filled_quantity=Decimal("2"),
            exchange_order_id=ORDER_ID,
        ),
    )
    assert over.status is LegStatus.NEEDS_REVIEW
    assert over.filled_quantity == Decimal("0.4")


def test_cancel_confirmed_keeps_filled_quantity() -> None:
    partial = leg_in(LegStatus.PARTIALLY_FILLED)
    cancelled = apply(partial, CancelConfirmed(sequence=next_seq(partial), attempt_no=1))
    assert cancelled.status is LegStatus.CANCELLED
    assert cancelled.filled_quantity == Decimal("0.4")


@pytest.mark.parametrize(
    "status",
    [
        LegStatus.SENDING,
        LegStatus.UNCLEAR,
        LegStatus.OPEN,
        LegStatus.PARTIALLY_FILLED,
        LegStatus.FILLED,
        LegStatus.PENDING,
        LegStatus.CANCELLED,
        LegStatus.SKIPPED_INVALID,
        LegStatus.NEEDS_REVIEW,
    ],
)
def test_resend_refused_outside_clear_failures(status: LegStatus) -> None:
    leg = leg_in(status)
    with pytest.raises(IllegalTransition):
        apply(
            leg,
            ResendRequested(
                sequence=next_seq(leg),
                attempt_no=last_attempt_no(leg),
                now_ms=NOW_LATE,
            ),
        )
    assert can_resend(leg) is False


def test_resend_creates_the_next_attempt_only_after_attempt_started() -> None:
    rejected = leg_in(LegStatus.REJECTED)
    pending = apply(
        rejected,
        ResendRequested(sequence=next_seq(rejected), attempt_no=1, now_ms=NOW_LATE),
    )
    assert pending.status is LegStatus.PENDING
    assert len(pending.attempts) == 1
    started = apply(
        pending,
        AttemptStarted(
            sequence=next_seq(pending),
            attempt_no=2,
            not_before_lookup_ms=100,
            claim_id="claim1",
        ),
    )
    assert started.status is LegStatus.SENDING
    assert [item.attempt_no for item in started.attempts] == [1, 2]
    ids = [item.client_order_id for item in started.attempts]
    assert ids[0] != ids[1]
    assert ids[1] == derive_client_order_id(REQUEST_ID, LEG_ID, 2)
    with pytest.raises(IllegalTransition):
        apply(
            pending,
            AttemptStarted(
                sequence=next_seq(pending),
                attempt_no=1,
                not_before_lookup_ms=100,
                claim_id="claim1",
            ),
        )


def test_duplicate_last_sequence_is_exact_noop() -> None:
    started = apply(
        pending_leg(),
        AttemptStarted(sequence=1, attempt_no=1, not_before_lookup_ms=50, claim_id="claim1"),
    )
    again = apply(
        started,
        AttemptStarted(sequence=1, attempt_no=1, not_before_lookup_ms=50, claim_id="claim1"),
    )
    assert again is started


def test_sequence_gap_and_out_of_order_are_illegal() -> None:
    started = apply(
        pending_leg(),
        AttemptStarted(sequence=1, attempt_no=1, not_before_lookup_ms=50, claim_id="claim1"),
    )
    with pytest.raises(IllegalTransition, match="gap"):
        apply(started, AdapterRejected(sequence=3, attempt_no=1, reason="no"))
    placed = apply(
        started,
        AdapterPlaced(
            sequence=2,
            attempt_no=1,
            order_status=OrderStatus.OPEN,
            filled_quantity=Decimal("0"),
            exchange_order_id=ORDER_ID,
        ),
    )
    with pytest.raises(IllegalTransition, match="out of order"):
        apply(placed, AdapterRejected(sequence=1, attempt_no=1, reason="no"))


def test_contradiction_order_report_on_rejected_attempt() -> None:
    rejected = leg_in(LegStatus.REJECTED)
    result = apply(
        rejected,
        LookupFound(
            sequence=next_seq(rejected),
            attempt_no=1,
            order_status=OrderStatus.OPEN,
            filled_quantity=Decimal("0"),
            exchange_order_id=ORDER_ID,
        ),
    )
    assert result.status is LegStatus.NEEDS_REVIEW


def test_fold_equals_live_state() -> None:
    start = pending_leg()
    events = [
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
            filled_quantity=QUANTITY,
            exchange_order_id=ORDER_ID,
        ),
    ]
    live = start
    for event in events:
        live = apply(live, event)
    assert fold(start, events) == live
    assert live.status is LegStatus.FILLED


@pytest.mark.parametrize("status", list(LegStatus))
def test_can_send_and_can_resend_mirror_the_rules(status: LegStatus) -> None:
    leg = leg_in(status)
    assert can_send(leg) is (status is LegStatus.PENDING)
    assert can_resend(leg) is (
        status in {LegStatus.REJECTED, LegStatus.NOT_PLACED, LegStatus.FAILED_NOT_SENT}
    )
    if status in {LegStatus.UNCLEAR, LegStatus.SENDING}:
        assert can_send(leg) is False
        assert can_resend(leg) is False


def test_late_higher_fill_on_filled_goes_to_needs_review() -> None:
    filled = leg_in(LegStatus.FILLED)
    result = apply(
        filled,
        FillUpdate(
            sequence=next_seq(filled),
            attempt_no=1,
            order_status=OrderStatus.FILLED,
            filled_quantity=Decimal("1"),
            exchange_order_id=ORDER_ID,
        ),
    )
    assert result.status is LegStatus.FILLED
    late = apply(
        filled,
        AdapterPlaced(
            sequence=next_seq(filled),
            attempt_no=1,
            order_status=OrderStatus.FILLED,
            filled_quantity=Decimal("1"),
            exchange_order_id=ORDER_ID,
        ),
    )
    assert late.status is LegStatus.FILLED
    cancelled = leg_in(LegStatus.CANCELLED, filled="0.4")
    higher = apply(
        cancelled,
        LookupFound(
            sequence=next_seq(cancelled),
            attempt_no=1,
            order_status=OrderStatus.PARTIALLY_FILLED,
            filled_quantity=Decimal("0.6"),
            exchange_order_id=ORDER_ID,
        ),
    )
    assert higher.status is LegStatus.NEEDS_REVIEW
    assert higher.filled_quantity == Decimal("0.4")


def test_late_lower_fill_on_cancelled_goes_to_needs_review() -> None:
    cancelled = leg_in(LegStatus.CANCELLED, filled="0.4")
    result = apply(
        cancelled,
        FillUpdate(
            sequence=next_seq(cancelled),
            attempt_no=1,
            order_status=OrderStatus.PARTIALLY_FILLED,
            filled_quantity=Decimal("0.2"),
            exchange_order_id=ORDER_ID,
        ),
    )
    assert result.status is LegStatus.NEEDS_REVIEW
    equal = apply(
        cancelled,
        FillUpdate(
            sequence=next_seq(cancelled),
            attempt_no=1,
            order_status=OrderStatus.PARTIALLY_FILLED,
            filled_quantity=Decimal("0.4"),
            exchange_order_id=ORDER_ID,
        ),
    )
    assert equal.status is LegStatus.CANCELLED


def test_order_report_on_skipped_invalid_goes_to_needs_review() -> None:
    skipped = leg_in(LegStatus.SKIPPED_INVALID)
    for event in (
        AdapterPlaced(
            sequence=next_seq(skipped),
            attempt_no=1,
            order_status=OrderStatus.OPEN,
            filled_quantity=Decimal("0"),
            exchange_order_id=ORDER_ID,
        ),
        LookupFound(
            sequence=next_seq(skipped),
            attempt_no=1,
            order_status=OrderStatus.OPEN,
            filled_quantity=Decimal("0"),
            exchange_order_id=ORDER_ID,
        ),
        FillUpdate(
            sequence=next_seq(skipped),
            attempt_no=1,
            order_status=OrderStatus.OPEN,
            filled_quantity=Decimal("0"),
            exchange_order_id=ORDER_ID,
        ),
    ):
        result = apply(skipped, event)
        assert result.status is LegStatus.NEEDS_REVIEW


def test_order_report_for_unknown_attempt_goes_to_needs_review() -> None:
    opened = leg_in(LegStatus.OPEN)
    result = apply(
        opened,
        FillUpdate(
            sequence=next_seq(opened),
            attempt_no=9,
            order_status=OrderStatus.PARTIALLY_FILLED,
            filled_quantity=Decimal("0.4"),
            exchange_order_id=ORDER_ID,
        ),
    )
    assert result.status is LegStatus.NEEDS_REVIEW


def test_needs_review_stays_absorbing_after_late_fill() -> None:
    review = leg_in(LegStatus.NEEDS_REVIEW)
    result = apply(
        review,
        FillUpdate(
            sequence=next_seq(review),
            attempt_no=1,
            order_status=OrderStatus.FILLED,
            filled_quantity=Decimal("1"),
            exchange_order_id=ORDER_ID,
        ),
    )
    assert result.status is LegStatus.NEEDS_REVIEW


def _unclear_with_times(not_before: int, conclusive: int):
    started = apply(
        pending_leg(),
        AttemptStarted(
            sequence=1,
            attempt_no=1,
            not_before_lookup_ms=not_before,
            claim_id="claim1",
        ),
    )
    return apply(
        started,
        AdapterUnclear(sequence=2, attempt_no=1, conclusive_after_ms=conclusive),
    )


def test_lookup_not_found_waits_when_conclusive_is_before_not_before() -> None:
    unclear = _unclear_with_times(not_before=300, conclusive=100)
    early = apply(unclear, LookupNotFound(sequence=3, attempt_no=1, now_ms=200))
    assert early is unclear
    ready = apply(unclear, LookupNotFound(sequence=3, attempt_no=1, now_ms=300))
    assert ready.status is LegStatus.NOT_PLACED


def test_lookup_not_found_waits_when_conclusive_is_after_not_before() -> None:
    unclear = _unclear_with_times(not_before=100, conclusive=400)
    early = apply(unclear, LookupNotFound(sequence=3, attempt_no=1, now_ms=200))
    assert early is unclear
    ready = apply(unclear, LookupNotFound(sequence=3, attempt_no=1, now_ms=400))
    assert ready.status is LegStatus.NOT_PLACED


def test_operation_not_applied_waits_when_conclusive_is_before_not_before() -> None:
    unclear = _unclear_with_times(not_before=300, conclusive=100)
    early = apply(
        unclear, OperationNotApplied(sequence=3, attempt_no=1, now_ms=200)
    )
    assert early is unclear
    ready = apply(
        unclear, OperationNotApplied(sequence=3, attempt_no=1, now_ms=300)
    )
    assert ready.status is LegStatus.NOT_PLACED


def test_operation_not_applied_waits_when_conclusive_is_after_not_before() -> None:
    unclear = _unclear_with_times(not_before=100, conclusive=400)
    early = apply(
        unclear, OperationNotApplied(sequence=3, attempt_no=1, now_ms=200)
    )
    assert early is unclear
    ready = apply(
        unclear, OperationNotApplied(sequence=3, attempt_no=1, now_ms=400)
    )
    assert ready.status is LegStatus.NOT_PLACED


def test_quantities_remain_decimal() -> None:
    filled = apply(
        leg_in(LegStatus.OPEN),
        FillUpdate(
            sequence=3,
            attempt_no=1,
            order_status=OrderStatus.PARTIALLY_FILLED,
            filled_quantity=Decimal("0.25"),
            exchange_order_id=ORDER_ID,
        ),
    )
    assert isinstance(filled.quantity, Decimal)
    assert isinstance(filled.filled_quantity, Decimal)
    assert not isinstance(filled.filled_quantity, float)


def _manual(
    leg,
    resolution: ManualResolution,
    filled: str,
    *,
    exchange_order_id: str | None = ORDER_ID,
) -> ManualResolved:
    return ManualResolved(
        sequence=next_seq(leg),
        resolution=resolution,
        filled_quantity=Decimal(filled),
        exchange_order_id=exchange_order_id,
        note="checked",
        actor="op1",
        actor_kind=ActorKind.OPERATOR,
    )


@pytest.mark.parametrize("status", [LegStatus.NEEDS_REVIEW, LegStatus.UNCLEAR])
@pytest.mark.parametrize(
    ("resolution", "filled", "leg_status", "attempt_state"),
    [
        (ManualResolution.FILLED, "1", LegStatus.FILLED, AttemptState.PLACED),
        (ManualResolution.CANCELLED, "0.4", LegStatus.CANCELLED, AttemptState.PLACED),
    ],
)
def test_manual_resolution_from_review_and_unclear(
    status, resolution, filled, leg_status, attempt_state
) -> None:
    leg = leg_in(status)
    result = apply(leg, _manual(leg, resolution, filled))
    assert result.status is leg_status
    assert result.filled_quantity == Decimal(filled)
    assert result.attempts[-1].state is attempt_state
    assert result.version == leg.version + 1
    assert result.last_sequence == leg.last_sequence + 1


def test_manual_not_placed_from_unclear() -> None:
    unclear = leg_in(LegStatus.UNCLEAR)
    result = apply(unclear, _manual(unclear, ManualResolution.NOT_PLACED, "0"))
    assert result.status is LegStatus.NOT_PLACED
    assert result.filled_quantity == Decimal("0")
    assert result.attempts[-1].state is AttemptState.NOT_PLACED
    assert can_resend(result)


def test_manual_not_placed_from_needs_review_when_attempt_is_not_placed() -> None:
    rejected = leg_in(LegStatus.REJECTED)
    review = apply(
        rejected,
        LookupFound(
            sequence=next_seq(rejected),
            attempt_no=1,
            order_status=OrderStatus.OPEN,
            filled_quantity=Decimal("0"),
            exchange_order_id=ORDER_ID,
        ),
    )
    assert review.status is LegStatus.NEEDS_REVIEW
    result = apply(review, _manual(review, ManualResolution.NOT_PLACED, "0"))
    assert result.status is LegStatus.NOT_PLACED
    assert result.attempts[-1].state is AttemptState.REJECTED
    assert can_resend(result)


@pytest.mark.parametrize(
    ("resolution", "filled"),
    [
        (ManualResolution.FILLED, "0.4"),
        (ManualResolution.CANCELLED, "1.1"),
        (ManualResolution.NOT_PLACED, "0.2"),
    ],
)
def test_manual_resolution_rejects_invalid_quantities(resolution, filled) -> None:
    unclear = leg_in(LegStatus.UNCLEAR)
    with pytest.raises(IllegalTransition):
        apply(unclear, _manual(unclear, resolution, filled))


def test_manual_not_placed_is_illegal_when_last_attempt_is_placed() -> None:
    review = leg_in(LegStatus.NEEDS_REVIEW)
    assert review.attempts[-1].state is AttemptState.PLACED
    with pytest.raises(IllegalTransition):
        apply(review, _manual(review, ManualResolution.NOT_PLACED, "0"))


@pytest.mark.parametrize(
    "status",
    [
        LegStatus.PENDING,
        LegStatus.SENDING,
        LegStatus.OPEN,
        LegStatus.PARTIALLY_FILLED,
        LegStatus.FILLED,
        LegStatus.CANCELLED,
        LegStatus.REJECTED,
        LegStatus.NOT_PLACED,
        LegStatus.FAILED_NOT_SENT,
        LegStatus.SKIPPED_INVALID,
    ],
)
def test_manual_resolution_is_illegal_from_other_statuses(status: LegStatus) -> None:
    leg = leg_in(status)
    with pytest.raises(IllegalTransition):
        apply(leg, _manual(leg, ManualResolution.FILLED, "1"))


def test_overfill_needs_review_can_be_resolved_as_cancelled() -> None:
    review = leg_in(LegStatus.NEEDS_REVIEW)
    result = apply(review, _manual(review, ManualResolution.CANCELLED, "0.4"))
    assert result.status is LegStatus.CANCELLED
    assert result.filled_quantity == Decimal("0.4")


def test_manually_resolved_leg_follows_absorbing_rules() -> None:
    unclear = leg_in(LegStatus.UNCLEAR)
    filled = apply(unclear, _manual(unclear, ManualResolution.FILLED, "1"))
    absorbed = apply(
        filled,
        LookupFound(
            sequence=next_seq(filled),
            attempt_no=1,
            order_status=OrderStatus.FILLED,
            filled_quantity=Decimal("1"),
            exchange_order_id=ORDER_ID,
        ),
    )
    assert absorbed.status is LegStatus.FILLED
    with pytest.raises(IllegalTransition):
        apply(
            filled,
            LookupNotFound(sequence=next_seq(filled), attempt_no=1, now_ms=NOW_LATE),
        )


def test_manual_resolution_fold_matches_live_state() -> None:
    unclear = leg_in(LegStatus.UNCLEAR)
    event = _manual(unclear, ManualResolution.CANCELLED, "0")
    live = apply(unclear, event)
    started = apply(
        pending_leg(),
        AttemptStarted(
            sequence=1, attempt_no=1, not_before_lookup_ms=100, claim_id="claim1"
        ),
    )
    rebuilt = fold(
        pending_leg(),
        [
            AttemptStarted(
                sequence=1, attempt_no=1, not_before_lookup_ms=100, claim_id="claim1"
            ),
            AdapterUnclear(sequence=2, attempt_no=1, conclusive_after_ms=CONCLUSIVE),
            event,
        ],
    )
    del started
    assert rebuilt == live


def test_operation_done_from_sending_and_unclear() -> None:
    sending = leg_in(LegStatus.SENDING)
    done = apply(sending, OperationDone(sequence=next_seq(sending), attempt_no=1))
    assert done.status is LegStatus.DONE
    assert done.filled_quantity == Decimal("0")
    assert done.attempts[-1].state is AttemptState.PLACED
    assert done.attempts[-1].exchange_order_id is None
    assert done.attempts[-1].conclusive_after_ms is None
    unclear = leg_in(LegStatus.UNCLEAR)
    from_unclear = apply(
        unclear, OperationDone(sequence=next_seq(unclear), attempt_no=1)
    )
    assert from_unclear.status is LegStatus.DONE
    assert from_unclear.attempts[-1].state is AttemptState.PLACED
    assert from_unclear.attempts[-1].conclusive_after_ms is None


def test_operation_not_applied_from_unclear_is_resendable() -> None:
    unclear = leg_in(LegStatus.UNCLEAR)
    missing = apply(
        unclear,
        OperationNotApplied(
            sequence=next_seq(unclear), attempt_no=1, now_ms=NOW_LATE
        ),
    )
    assert missing.status is LegStatus.NOT_PLACED
    assert missing.attempts[-1].state is AttemptState.NOT_PLACED
    assert can_resend(missing)


def test_operation_done_is_illegal_on_the_wrong_attempt() -> None:
    sending = leg_in(LegStatus.SENDING)
    with pytest.raises(IllegalTransition):
        apply(sending, OperationDone(sequence=next_seq(sending), attempt_no=2))
    opened = leg_in(LegStatus.OPEN)
    with pytest.raises(IllegalTransition):
        apply(opened, OperationDone(sequence=next_seq(opened), attempt_no=1))
    sending_leg = leg_in(LegStatus.SENDING)
    with pytest.raises(IllegalTransition):
        apply(
            sending_leg,
            OperationNotApplied(
                sequence=next_seq(sending_leg), attempt_no=1, now_ms=NOW_LATE
            ),
        )


def test_contradicting_fill_on_done_goes_to_needs_review() -> None:
    done = leg_in(LegStatus.DONE)
    result = apply(
        done,
        FillUpdate(
            sequence=next_seq(done),
            attempt_no=1,
            order_status=OrderStatus.PARTIALLY_FILLED,
            filled_quantity=Decimal("0.4"),
            exchange_order_id=ORDER_ID,
        ),
    )
    assert result.status is LegStatus.NEEDS_REVIEW


def test_manual_operation_done_from_review_and_unclear() -> None:
    unclear = leg_in(LegStatus.UNCLEAR)
    result = apply(unclear, _manual(unclear, ManualResolution.OPERATION_DONE, "0"))
    assert result.status is LegStatus.DONE
    assert result.filled_quantity == Decimal("0")
    assert result.attempts[-1].state is AttemptState.PLACED
    review = leg_in(LegStatus.NEEDS_REVIEW)
    reviewed = apply(review, _manual(review, ManualResolution.OPERATION_DONE, "0"))
    assert reviewed.status is LegStatus.DONE


def test_manual_operation_done_rejects_a_nonzero_fill() -> None:
    unclear = leg_in(LegStatus.UNCLEAR)
    with pytest.raises(IllegalTransition):
        apply(unclear, _manual(unclear, ManualResolution.OPERATION_DONE, "0.4"))


def test_resend_after_manual_not_placed() -> None:
    unclear = leg_in(LegStatus.UNCLEAR)
    missing = apply(unclear, _manual(unclear, ManualResolution.NOT_PLACED, "0"))
    pending = apply(
        missing, ResendRequested(sequence=next_seq(missing), attempt_no=1, now_ms=NOW_LATE)
    )
    assert pending.status is LegStatus.PENDING
    assert can_send(pending)
