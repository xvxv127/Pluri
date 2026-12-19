from collections.abc import Sequence
from decimal import Decimal

from pluri_api.domain.enums import OrderStatus
from pluri_api.domain.errors import TradingError
from pluri_api.domain.ids import derive_client_order_id
from pluri_api.engine.enums import ActionStatus, AttemptState, LegStatus, ManualResolution
from pluri_api.engine.models import (
    Action,
    AdapterNotSent,
    AdapterPlaced,
    AdapterRejected,
    AdapterUnclear,
    Attempt,
    AttemptStarted,
    CancelConfirmed,
    EngineEvent,
    FillUpdate,
    Leg,
    LookupFound,
    LookupNotFound,
    LookupRejected,
    ManualResolved,
    OperationDone,
    OperationNotApplied,
    PreflightFailed,
    ResendRequested,
    fill_matches_status,
)

ABSORBING_STATUSES = frozenset(
    {
        LegStatus.FILLED,
        LegStatus.CANCELLED,
        LegStatus.SKIPPED_INVALID,
        LegStatus.NEEDS_REVIEW,
        LegStatus.DONE,
    }
)
RESENDABLE_STATUSES = frozenset(
    {LegStatus.REJECTED, LegStatus.NOT_PLACED, LegStatus.FAILED_NOT_SENT}
)
CONTRADICTION_ATTEMPT_STATES = frozenset(
    {AttemptState.NOT_PLACED, AttemptState.REJECTED, AttemptState.NOT_SENT}
)
IN_PROGRESS_STATUSES = frozenset(
    {
        LegStatus.SENDING,
        LegStatus.UNCLEAR,
        LegStatus.OPEN,
        LegStatus.PARTIALLY_FILLED,
    }
)
TERMINAL_STATUSES = frozenset(
    {
        LegStatus.SKIPPED_INVALID,
        LegStatus.FILLED,
        LegStatus.REJECTED,
        LegStatus.NOT_PLACED,
        LegStatus.CANCELLED,
        LegStatus.FAILED_NOT_SENT,
        LegStatus.DONE,
    }
)
_ORDER_REPORT_EVENTS = (AdapterPlaced, LookupFound, FillUpdate)
_LEG_STATUS_FROM_ORDER = {
    OrderStatus.OPEN: LegStatus.OPEN,
    OrderStatus.PARTIALLY_FILLED: LegStatus.PARTIALLY_FILLED,
    OrderStatus.FILLED: LegStatus.FILLED,
    OrderStatus.CANCELLED: LegStatus.CANCELLED,
}


class IllegalTransition(TradingError):
    """The event is not allowed for this leg in its current state."""

    code = "illegal_transition"


def can_send(leg: Leg) -> bool:
    """True only when the leg is PENDING and has no live attempt."""
    return leg.status is LegStatus.PENDING


def can_resend(leg: Leg) -> bool:
    """True only after a clear failure that never left a live order."""
    return leg.status in RESENDABLE_STATUSES


def derive_action_status(action: Action) -> ActionStatus:
    """Derive the action status from its legs. Never stored as truth.

    Exact table, applied in this order:
    1. Any leg NEEDS_REVIEW -> NEEDS_ATTENTION.
    2. Every leg PENDING -> PENDING.
    3. Any leg SENDING, UNCLEAR, OPEN or PARTIALLY_FILLED -> IN_PROGRESS.
    4. Any leg PENDING while another leg has left PENDING -> IN_PROGRESS.
    5. Every leg FILLED or DONE -> COMPLETED.
    6. Every leg terminal, at least one successful leg or fill, and
       not every leg successful -> COMPLETED_WITH_FAILURES.
    7. Every leg terminal and no successful leg and no fill -> FAILED.

    A successful leg is FILLED or DONE. DONE has no fill, so it is not
    treated as a fill for the partial-fill rule. Terminal for this table:
    SKIPPED_INVALID, FILLED, DONE, REJECTED, NOT_PLACED, CANCELLED,
    FAILED_NOT_SENT. A later resend can move a FAILED or
    COMPLETED_WITH_FAILURES action back to IN_PROGRESS.
    """
    statuses = [leg.status for leg in action.legs]
    if any(status is LegStatus.NEEDS_REVIEW for status in statuses):
        return ActionStatus.NEEDS_ATTENTION
    if all(status is LegStatus.PENDING for status in statuses):
        return ActionStatus.PENDING
    if any(status in IN_PROGRESS_STATUSES for status in statuses):
        return ActionStatus.IN_PROGRESS
    if any(status is LegStatus.PENDING for status in statuses):
        return ActionStatus.IN_PROGRESS
    if all(status in {LegStatus.FILLED, LegStatus.DONE} for status in statuses):
        return ActionStatus.COMPLETED
    if all(status in TERMINAL_STATUSES for status in statuses):
        if any(
            leg.status in {LegStatus.FILLED, LegStatus.DONE} or leg.filled_quantity > 0
            for leg in action.legs
        ):
            return ActionStatus.COMPLETED_WITH_FAILURES
        return ActionStatus.FAILED
    raise IllegalTransition("action status could not be derived")


def fold(leg: Leg, events: Sequence[EngineEvent]) -> Leg:
    """Apply events in order. The result must match live sequential apply."""
    current = leg
    for event in events:
        current = apply(current, event)
    return current


def apply(leg: Leg, event: EngineEvent) -> Leg:
    """Return a new leg after one event, or raise IllegalTransition.

    A duplicate of the last applied sequence is an exact no-op. A LookupNotFound
    or OperationNotApplied before max(conclusive_after_ms, not_before_lookup_ms)
    is also an exact no-op and does not consume the sequence, so the same read
    may be retried.
    A late fill on FILLED or CANCELLED, or any order report on SKIPPED_INVALID
    or for an unknown attempt, goes to NEEDS_REVIEW.
    """
    if not isinstance(event, EngineEvent):
        raise IllegalTransition("event type is not recognised")
    if leg.last_sequence > 0 and event.sequence == leg.last_sequence:
        return leg
    if event.sequence < leg.last_sequence:
        raise IllegalTransition("event sequence is out of order")
    if event.sequence > leg.last_sequence + 1:
        raise IllegalTransition("event sequence has a gap")
    if event.sequence != leg.last_sequence + 1:
        raise IllegalTransition("event sequence is out of order")

    if isinstance(event, ManualResolved):
        return _manual_resolved(leg, event)

    if _is_contradiction(leg, event):
        return _needs_review(leg, event)

    if leg.status is LegStatus.NEEDS_REVIEW:
        if isinstance(event, ResendRequested):
            raise IllegalTransition("resend is refused in this status")
        return _absorb(leg, event)
    if (
        isinstance(event, (LookupNotFound, OperationNotApplied))
        and leg.status is LegStatus.UNCLEAR
        and _lookup_is_early(leg, event)
    ):
        return leg
    if leg.status in ABSORBING_STATUSES:
        if isinstance(event, (FillUpdate, CancelConfirmed, AdapterPlaced, LookupFound)):
            return _absorb(leg, event)
        raise IllegalTransition("this status is absorbing")

    if isinstance(event, PreflightFailed):
        return _preflight_failed(leg, event)
    if isinstance(event, AttemptStarted):
        return _attempt_started(leg, event)
    if isinstance(event, AdapterPlaced):
        return _adapter_placed(leg, event)
    if isinstance(event, AdapterRejected):
        return _adapter_rejected(leg, event)
    if isinstance(event, AdapterNotSent):
        return _adapter_not_sent(leg, event)
    if isinstance(event, AdapterUnclear):
        return _adapter_unclear(leg, event)
    if isinstance(event, LookupFound):
        return _lookup_found(leg, event)
    if isinstance(event, LookupNotFound):
        return _lookup_not_found(leg, event)
    if isinstance(event, LookupRejected):
        return _lookup_rejected(leg, event)
    if isinstance(event, FillUpdate):
        return _fill_update(leg, event)
    if isinstance(event, CancelConfirmed):
        return _cancel_confirmed(leg, event)
    if isinstance(event, OperationDone):
        return _operation_done(leg, event)
    if isinstance(event, OperationNotApplied):
        return _operation_not_applied(leg, event)
    if isinstance(event, ResendRequested):
        return _resend_requested(leg, event)
    if isinstance(event, ManualResolved):
        return _manual_resolved(leg, event)
    raise IllegalTransition("event type is not recognised")


def _is_contradiction(leg: Leg, event: EngineEvent) -> bool:
    if isinstance(event, FillUpdate) and event.filled_quantity < leg.filled_quantity:
        return True
    if isinstance(event, _ORDER_REPORT_EVENTS) and event.filled_quantity > leg.quantity:
        return True
    if isinstance(event, _ORDER_REPORT_EVENTS):
        if leg.status is LegStatus.SKIPPED_INVALID:
            return True
        attempt = _attempt_by_no(leg, event.attempt_no)
        if attempt is None:
            return True
        if attempt.state in CONTRADICTION_ATTEMPT_STATES:
            return True
        if leg.status in {LegStatus.FILLED, LegStatus.CANCELLED, LegStatus.DONE}:
            if event.filled_quantity != leg.filled_quantity:
                return True
    return False


def _lookup_ready_at(leg: Leg) -> int:
    last = leg.attempts[-1]
    conclusive = last.conclusive_after_ms
    if conclusive is None:
        raise IllegalTransition("UNCLEAR attempt is missing conclusive_after_ms")
    return max(conclusive, last.not_before_lookup_ms)


def _lookup_is_early(leg: Leg, event: LookupNotFound | OperationNotApplied) -> bool:
    _require_unclear(leg, event.attempt_no)
    return event.now_ms < _lookup_ready_at(leg)


def _preflight_failed(leg: Leg, event: PreflightFailed) -> Leg:
    if leg.status is not LegStatus.PENDING or leg.attempts:
        raise IllegalTransition("PreflightFailed is allowed only on a fresh PENDING leg")
    return _commit(leg, event, status=LegStatus.SKIPPED_INVALID)


def _attempt_started(leg: Leg, event: AttemptStarted) -> Leg:
    if not can_send(leg):
        raise IllegalTransition("AttemptStarted is allowed only from PENDING")
    expected = len(leg.attempts) + 1
    if event.attempt_no != expected:
        raise IllegalTransition("attempt_no must be the next consecutive number")
    attempt = Attempt(
        attempt_no=event.attempt_no,
        client_order_id=derive_client_order_id(leg.request_id, leg.leg_id, event.attempt_no),
        state=AttemptState.SENDING,
        not_before_lookup_ms=event.not_before_lookup_ms,
    )
    return _commit(
        leg,
        event,
        status=LegStatus.SENDING,
        attempts=(*leg.attempts, attempt),
    )


def _adapter_placed(leg: Leg, event: AdapterPlaced) -> Leg:
    _require_sending(leg, event.attempt_no)
    return _place_from_report(leg, event, event.order_status, event.filled_quantity)


def _adapter_rejected(leg: Leg, event: AdapterRejected) -> Leg:
    _require_sending(leg, event.attempt_no)
    attempts = _update_last(
        leg,
        state=AttemptState.REJECTED,
        reason=event.reason,
        conclusive_after_ms=None,
    )
    return _commit(leg, event, status=LegStatus.REJECTED, attempts=attempts)


def _adapter_not_sent(leg: Leg, event: AdapterNotSent) -> Leg:
    _require_sending(leg, event.attempt_no)
    attempts = _update_last(
        leg,
        state=AttemptState.NOT_SENT,
        reason=event.reason,
        conclusive_after_ms=None,
    )
    return _commit(leg, event, status=LegStatus.FAILED_NOT_SENT, attempts=attempts)


def _adapter_unclear(leg: Leg, event: AdapterUnclear) -> Leg:
    _require_sending(leg, event.attempt_no)
    attempts = _update_last(
        leg,
        state=AttemptState.UNCLEAR,
        conclusive_after_ms=event.conclusive_after_ms,
    )
    return _commit(leg, event, status=LegStatus.UNCLEAR, attempts=attempts)


def _lookup_found(leg: Leg, event: LookupFound) -> Leg:
    _require_unclear(leg, event.attempt_no)
    return _place_from_report(leg, event, event.order_status, event.filled_quantity)


def _lookup_not_found(leg: Leg, event: LookupNotFound) -> Leg:
    _require_unclear(leg, event.attempt_no)
    if event.now_ms < _lookup_ready_at(leg):
        return leg
    attempts = _update_last(
        leg,
        state=AttemptState.NOT_PLACED,
        conclusive_after_ms=None,
    )
    return _commit(leg, event, status=LegStatus.NOT_PLACED, attempts=attempts)


def _lookup_rejected(leg: Leg, event: LookupRejected) -> Leg:
    _require_unclear(leg, event.attempt_no)
    attempts = _update_last(
        leg,
        state=AttemptState.REJECTED,
        reason=event.reason,
        conclusive_after_ms=None,
    )
    return _commit(leg, event, status=LegStatus.REJECTED, attempts=attempts)


def _fill_update(leg: Leg, event: FillUpdate) -> Leg:
    if leg.status not in {LegStatus.OPEN, LegStatus.PARTIALLY_FILLED}:
        raise IllegalTransition("FillUpdate is allowed only while the order is working")
    _require_attempt(leg, event.attempt_no)
    if event.attempt_no != leg.attempts[-1].attempt_no:
        raise IllegalTransition("FillUpdate must name the last attempt")
    if event.filled_quantity < leg.filled_quantity:
        return _needs_review(leg, event)
    if not fill_matches_status(event.order_status, event.filled_quantity, leg.quantity):
        raise IllegalTransition("FillUpdate status does not match filled_quantity")
    if (
        leg.status is LegStatus.PARTIALLY_FILLED
        and event.order_status is OrderStatus.OPEN
    ):
        raise IllegalTransition("filled quantity cannot move backwards")
    _require_same_order_id(leg, event.exchange_order_id)
    attempts = _update_last(leg, exchange_order_id=event.exchange_order_id)
    return _commit(
        leg,
        event,
        status=_LEG_STATUS_FROM_ORDER[event.order_status],
        filled_quantity=event.filled_quantity,
        attempts=attempts,
    )


def _operation_done(leg: Leg, event: OperationDone) -> Leg:
    """Mark a cancel, cancel-all or leverage attempt as confirmed.

    The machine does not know the action kind. Callers must emit this only
    for CANCEL, CANCEL_ALL and SET_LEVERAGE.
    """
    if not leg.attempts:
        raise IllegalTransition("OperationDone requires an attempt")
    last = leg.attempts[-1]
    if last.state not in {AttemptState.SENDING, AttemptState.UNCLEAR}:
        raise IllegalTransition("OperationDone requires a SENDING or UNCLEAR attempt")
    if event.attempt_no != last.attempt_no:
        raise IllegalTransition("OperationDone must name the last attempt")
    if leg.status not in {LegStatus.SENDING, LegStatus.UNCLEAR}:
        raise IllegalTransition("OperationDone is allowed only while SENDING or UNCLEAR")
    if leg.filled_quantity != 0:
        raise IllegalTransition("DONE requires filled_quantity of zero")
    attempts = _update_last(
        leg,
        state=AttemptState.PLACED,
        conclusive_after_ms=None,
    )
    return _commit(leg, event, status=LegStatus.DONE, attempts=attempts)


def _operation_not_applied(leg: Leg, event: OperationNotApplied) -> Leg:
    """Mark an unclear operation as not applied, so the leg may be sent again.

    The machine does not know the action kind. Callers must emit this only
    for CANCEL, CANCEL_ALL and SET_LEVERAGE.
    """
    if leg.status is not LegStatus.UNCLEAR:
        raise IllegalTransition("OperationNotApplied is allowed only while UNCLEAR")
    if not leg.attempts or leg.attempts[-1].state is not AttemptState.UNCLEAR:
        raise IllegalTransition("OperationNotApplied requires an UNCLEAR attempt")
    if event.attempt_no != leg.attempts[-1].attempt_no:
        raise IllegalTransition("OperationNotApplied must name the last attempt")
    attempts = _update_last(
        leg,
        state=AttemptState.NOT_PLACED,
        conclusive_after_ms=None,
    )
    return _commit(leg, event, status=LegStatus.NOT_PLACED, attempts=attempts)


def _cancel_confirmed(leg: Leg, event: CancelConfirmed) -> Leg:
    if leg.status not in {LegStatus.OPEN, LegStatus.PARTIALLY_FILLED}:
        raise IllegalTransition("CancelConfirmed is allowed only while the order is working")
    _require_attempt(leg, event.attempt_no)
    if event.attempt_no != leg.attempts[-1].attempt_no:
        raise IllegalTransition("CancelConfirmed must name the last attempt")
    return _commit(leg, event, status=LegStatus.CANCELLED)


def _manual_resolved(leg: Leg, event: ManualResolved) -> Leg:
    """Apply a human decision. The operator fill replaces the recorded fill.

    The human report is the truth, even when the fill is lower than the
    recorded value. The previous value stays in the event log.
    """
    if leg.status not in {LegStatus.NEEDS_REVIEW, LegStatus.UNCLEAR}:
        raise IllegalTransition("manual resolution is allowed only from NEEDS_REVIEW or UNCLEAR")
    if not leg.attempts:
        raise IllegalTransition("manual resolution requires an attempt")
    last = leg.attempts[-1]
    if event.resolution is ManualResolution.FILLED:
        if event.filled_quantity != leg.quantity:
            raise IllegalTransition("FILLED requires filled_quantity equal to quantity")
        attempts = _update_last(
            leg,
            state=AttemptState.PLACED,
            conclusive_after_ms=None,
            exchange_order_id=(
                event.exchange_order_id
                if event.exchange_order_id is not None
                else last.exchange_order_id
            ),
        )
        return _commit(
            leg,
            event,
            status=LegStatus.FILLED,
            filled_quantity=event.filled_quantity,
            attempts=attempts,
        )
    if event.resolution is ManualResolution.OPERATION_DONE:
        if event.filled_quantity != 0:
            raise IllegalTransition("OPERATION_DONE requires filled_quantity of zero")
        attempts = _update_last(
            leg,
            state=AttemptState.PLACED,
            conclusive_after_ms=None,
            exchange_order_id=(
                event.exchange_order_id
                if event.exchange_order_id is not None
                else last.exchange_order_id
            ),
        )
        return _commit(
            leg,
            event,
            status=LegStatus.DONE,
            filled_quantity=event.filled_quantity,
            attempts=attempts,
        )
    if event.resolution is ManualResolution.CANCELLED:
        if event.filled_quantity > leg.quantity:
            raise IllegalTransition("CANCELLED filled_quantity cannot exceed quantity")
        attempts = _update_last(
            leg,
            state=AttemptState.PLACED,
            conclusive_after_ms=None,
            exchange_order_id=(
                event.exchange_order_id
                if event.exchange_order_id is not None
                else last.exchange_order_id
            ),
        )
        return _commit(
            leg,
            event,
            status=LegStatus.CANCELLED,
            filled_quantity=event.filled_quantity,
            attempts=attempts,
        )
    if event.filled_quantity != 0:
        raise IllegalTransition("NOT_PLACED requires filled_quantity of zero")
    if last.state is AttemptState.PLACED:
        raise IllegalTransition("a placed attempt cannot be resolved as NOT_PLACED")
    attempts = leg.attempts
    if last.state in {AttemptState.SENDING, AttemptState.UNCLEAR}:
        attempts = _update_last(
            leg,
            state=AttemptState.NOT_PLACED,
            conclusive_after_ms=None,
        )
    return _commit(
        leg,
        event,
        status=LegStatus.NOT_PLACED,
        filled_quantity=event.filled_quantity,
        attempts=attempts,
    )


def _resend_requested(leg: Leg, event: ResendRequested) -> Leg:
    if not can_resend(leg):
        raise IllegalTransition("resend is refused in this status")
    _require_attempt(leg, event.attempt_no)
    if event.attempt_no != leg.attempts[-1].attempt_no:
        raise IllegalTransition("ResendRequested must name the last attempt")
    return _commit(leg, event, status=LegStatus.PENDING)


def _place_from_report(
    leg: Leg,
    event: AdapterPlaced | LookupFound,
    order_status: OrderStatus,
    filled: Decimal,
) -> Leg:
    if filled > leg.quantity:
        return _needs_review(leg, event)
    if not fill_matches_status(order_status, filled, leg.quantity):
        raise IllegalTransition("order status does not match filled_quantity")
    attempts = _update_last(
        leg,
        state=AttemptState.PLACED,
        exchange_order_id=event.exchange_order_id,
        conclusive_after_ms=None,
    )
    return _commit(
        leg,
        event,
        status=_LEG_STATUS_FROM_ORDER[order_status],
        filled_quantity=filled,
        attempts=attempts,
    )


def _require_sending(leg: Leg, attempt_no: int) -> None:
    if leg.status is not LegStatus.SENDING:
        raise IllegalTransition("adapter result is allowed only while SENDING")
    _require_attempt(leg, attempt_no)
    if attempt_no != leg.attempts[-1].attempt_no:
        raise IllegalTransition("adapter result must name the last attempt")


def _require_unclear(leg: Leg, attempt_no: int) -> None:
    if leg.status is not LegStatus.UNCLEAR:
        raise IllegalTransition("lookup is allowed only while UNCLEAR")
    _require_attempt(leg, attempt_no)
    if attempt_no != leg.attempts[-1].attempt_no:
        raise IllegalTransition("lookup must name the last attempt")


def _require_attempt(leg: Leg, attempt_no: int) -> Attempt:
    attempt = _attempt_by_no(leg, attempt_no)
    if attempt is None:
        raise IllegalTransition("attempt_no does not exist on this leg")
    return attempt


def _attempt_by_no(leg: Leg, attempt_no: int) -> Attempt | None:
    for attempt in leg.attempts:
        if attempt.attempt_no == attempt_no:
            return attempt
    return None


def _require_same_order_id(leg: Leg, exchange_order_id: str) -> None:
    current = leg.attempts[-1].exchange_order_id
    if current is not None and current != exchange_order_id:
        raise IllegalTransition("exchange_order_id does not match the placed order")


def _update_last(leg: Leg, **changes: object) -> tuple[Attempt, ...]:
    last = Attempt.model_validate({**leg.attempts[-1].model_dump(), **changes})
    return (*leg.attempts[:-1], last)


def _needs_review(leg: Leg, event: EngineEvent) -> Leg:
    return _commit(leg, event, status=LegStatus.NEEDS_REVIEW)


def _absorb(leg: Leg, event: EngineEvent) -> Leg:
    return _commit(leg, event)


def _commit(leg: Leg, event: EngineEvent, **changes: object) -> Leg:
    payload = {
        **leg.model_dump(),
        "version": leg.version + 1,
        "last_sequence": event.sequence,
        **changes,
    }
    return Leg.model_validate(payload)
