from decimal import Decimal

from hypothesis import given, settings
from hypothesis import strategies as st
from tests.engine.helpers import ORDER_ID, pending_leg

from pluri_api.domain.enums import OrderStatus
from pluri_api.engine.enums import ActorKind, AttemptState, LegStatus, ManualResolution
from pluri_api.engine.machine import IllegalTransition, apply, fold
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

_ABSORBING = {
    LegStatus.FILLED,
    LegStatus.CANCELLED,
    LegStatus.SKIPPED_INVALID,
    LegStatus.NEEDS_REVIEW,
    LegStatus.DONE,
}
_EVENT_KINDS = (
    "preflight",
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
    "manual",
    "operation_done",
    "operation_not_applied",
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
        return AdapterRejected(
            sequence=sequence, attempt_no=max(attempt_no, 1), reason="no"
        )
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
        return LookupNotFound(
            sequence=sequence, attempt_no=max(attempt_no, 1), now_ms=now_ms
        )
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
    if kind == "operation_done":
        return OperationDone(sequence=sequence, attempt_no=max(attempt_no, 1))
    if kind == "operation_not_applied":
        return OperationNotApplied(
            sequence=sequence, attempt_no=max(attempt_no, 1), now_ms=now_ms
        )
    if kind == "manual":
        return ManualResolved(
            sequence=sequence,
            resolution=ManualResolution.CANCELLED,
            filled_quantity=Decimal("0"),
            note="checked",
            actor="op1",
            actor_kind=ActorKind.OPERATOR,
        )
    return ResendRequested(
        sequence=sequence, attempt_no=max(attempt_no, 1), now_ms=now_ms
    )


def _invariants(leg) -> None:
    live = [
        attempt
        for attempt in leg.attempts
        if attempt.state in {AttemptState.SENDING, AttemptState.UNCLEAR}
    ]
    assert len(live) <= 1
    if live:
        assert live[0] is leg.attempts[-1]
    assert leg.filled_quantity <= leg.quantity
    ids = [attempt.client_order_id for attempt in leg.attempts]
    assert len(ids) == len(set(ids))
    numbers = [attempt.attempt_no for attempt in leg.attempts]
    assert numbers == list(range(1, len(numbers) + 1))
    assert isinstance(leg.filled_quantity, Decimal)
    assert isinstance(leg.quantity, Decimal)


@given(
    kinds=st.lists(st.sampled_from(_EVENT_KINDS), min_size=1, max_size=25),
    fills=st.lists(
        st.sampled_from([Decimal("0"), Decimal("0.4"), Decimal("1"), Decimal("2")]),
        min_size=25,
        max_size=25,
    ),
    times=st.lists(st.integers(min_value=0, max_value=80), min_size=25, max_size=25),
    sequences=st.lists(st.integers(min_value=1, max_value=30), min_size=25, max_size=25),
)
@settings(max_examples=80, deadline=None)
def test_random_event_sequences_keep_invariants(
    kinds: list[str],
    fills: list[Decimal],
    times: list[int],
    sequences: list[int],
) -> None:
    leg = pending_leg()
    applied = []
    previous_fill = leg.filled_quantity
    previous_status = leg.status
    for index, kind in enumerate(kinds):
        event = _event(
            kind,
            sequences[index],
            len(leg.attempts) + (1 if kind == "start" else 0),
            fills[index],
            times[index],
        )
        try:
            nxt = apply(leg, event)
        except IllegalTransition:
            _invariants(leg)
            continue
        except Exception as exc:  # noqa: BLE001
            raise AssertionError(f"only IllegalTransition may be raised, got {exc!r}") from exc
        if previous_status is LegStatus.UNCLEAR and nxt.status is not LegStatus.UNCLEAR:
            assert kind in {
                "found",
                "not_found",
                "lookup_rejected",
                "manual",
                "operation_done",
                "operation_not_applied",
            }
        if previous_status is LegStatus.NEEDS_REVIEW and nxt.status is LegStatus.NEEDS_REVIEW:
            pass
        elif previous_status is LegStatus.NEEDS_REVIEW:
            assert kind == "manual"
        if previous_status in {
            LegStatus.FILLED,
            LegStatus.CANCELLED,
            LegStatus.SKIPPED_INVALID,
            LegStatus.DONE,
        }:
            if nxt.status is not previous_status:
                assert nxt.status is LegStatus.NEEDS_REVIEW
                assert kind in {"placed", "found", "fill"}
        if nxt.status is not LegStatus.NEEDS_REVIEW:
            assert (
                nxt.filled_quantity >= previous_fill
                or nxt.status is LegStatus.PENDING
                or kind == "manual"
            )
        _invariants(nxt)
        applied.append(event)
        previous_fill = nxt.filled_quantity
        previous_status = nxt.status
        leg = nxt
    assert fold(pending_leg(), applied) == leg
