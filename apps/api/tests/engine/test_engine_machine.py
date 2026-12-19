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
from pluri_api.engine.enums import AttemptState, LegStatus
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
    FillUpdate,
    CancelConfirmed,
    ResendRequested,
)

# Documented outcome of the representative event for each (status, event type).
# "illegal" means IllegalTransition. A LegStatus means that resulting status.
# Absorbing statuses keep their own status.
_ABSORB = {
    LegStatus.FILLED,
    LegStatus.CANCELLED,
    LegStatus.SKIPPED_INVALID,
    LegStatus.NEEDS_REVIEW,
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
        return status
    if status in {LegStatus.FILLED, LegStatus.CANCELLED, LegStatus.SKIPPED_INVALID}:
        if event_type in {FillUpdate, CancelConfirmed, AdapterPlaced, LookupFound}:
            return status
        return "illegal"
    if status in _CONTRADICTION_STATUSES and event_type in _CONTRADICTION_EVENTS:
        return LegStatus.NEEDS_REVIEW
    table: dict[tuple[LegStatus, type], LegStatus] = {
        (LegStatus.PENDING, PreflightFailed): LegStatus.SKIPPED_INVALID,
        (LegStatus.PENDING, AttemptStarted): LegStatus.SENDING,
        (LegStatus.SENDING, AdapterPlaced): LegStatus.OPEN,
        (LegStatus.SENDING, AdapterRejected): LegStatus.REJECTED,
        (LegStatus.SENDING, AdapterNotSent): LegStatus.FAILED_NOT_SENT,
        (LegStatus.SENDING, AdapterUnclear): LegStatus.UNCLEAR,
        (LegStatus.UNCLEAR, LookupFound): LegStatus.OPEN,
        (LegStatus.UNCLEAR, LookupNotFound): LegStatus.NOT_PLACED,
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
    if status in _ABSORB:
        assert result.filled_quantity == leg.filled_quantity
        assert result.attempts == leg.attempts


def test_pending_attempt_started_creates_attempt_one() -> None:
    leg = pending_leg()
    started = apply(
        leg, AttemptStarted(sequence=1, attempt_no=1, not_before_lookup_ms=50)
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


def test_unclear_is_moved_only_by_lookup() -> None:
    unclear = leg_in(LegStatus.UNCLEAR)
    for event_type in EVENT_TYPES:
        if event_type in {LookupFound, LookupNotFound}:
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
            ),
        )


def test_duplicate_last_sequence_is_exact_noop() -> None:
    started = apply(
        pending_leg(),
        AttemptStarted(sequence=1, attempt_no=1, not_before_lookup_ms=50),
    )
    again = apply(
        started,
        AttemptStarted(sequence=1, attempt_no=1, not_before_lookup_ms=50),
    )
    assert again is started


def test_sequence_gap_and_out_of_order_are_illegal() -> None:
    started = apply(
        pending_leg(),
        AttemptStarted(sequence=1, attempt_no=1, not_before_lookup_ms=50),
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
        AttemptStarted(sequence=1, attempt_no=1, not_before_lookup_ms=50),
        AdapterUnclear(sequence=2, attempt_no=1, conclusive_after_ms=CONCLUSIVE),
        LookupNotFound(sequence=3, attempt_no=1, now_ms=NOW_EARLY),
        LookupNotFound(sequence=3, attempt_no=1, now_ms=NOW_LATE),
        ResendRequested(sequence=4, attempt_no=1, now_ms=NOW_LATE),
        AttemptStarted(sequence=5, attempt_no=2, not_before_lookup_ms=50),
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
