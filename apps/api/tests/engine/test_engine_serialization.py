from decimal import Decimal

import pytest
from tests.engine.helpers import ORDER_ID, leg_in, pending_leg

from pluri_api.domain.enums import OrderStatus
from pluri_api.engine.enums import ActorKind, AttemptState, LegStatus, ManualResolution
from pluri_api.engine.machine import apply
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
from pluri_api.engine.serialization import (
    event_from_payload,
    event_to_payload,
    leg_from_payload,
    leg_to_payload,
)

_EVENTS = (
    PreflightFailed(sequence=1, reason="too small"),
    AttemptStarted(sequence=1, attempt_no=1, not_before_lookup_ms=50, claim_id="claim1"),
    AdapterPlaced(
        sequence=2,
        attempt_no=1,
        order_status=OrderStatus.PARTIALLY_FILLED,
        filled_quantity=Decimal("0.4"),
        exchange_order_id=ORDER_ID,
    ),
    AdapterRejected(sequence=2, attempt_no=1, reason="no"),
    AdapterNotSent(sequence=2, attempt_no=1, reason="connect"),
    AdapterUnclear(sequence=2, attempt_no=1, conclusive_after_ms=2000),
    LookupFound(
        sequence=3,
        attempt_no=1,
        order_status=OrderStatus.OPEN,
        filled_quantity=Decimal("0"),
        exchange_order_id=ORDER_ID,
    ),
    LookupNotFound(sequence=3, attempt_no=1, now_ms=2000),
    LookupRejected(sequence=3, attempt_no=1, reason="RejectedOnLookup"),
    FillUpdate(
        sequence=3,
        attempt_no=1,
        order_status=OrderStatus.FILLED,
        filled_quantity=Decimal("1"),
        exchange_order_id=ORDER_ID,
    ),
    CancelConfirmed(sequence=3, attempt_no=1),
    OperationDone(sequence=2, attempt_no=1),
    OperationNotApplied(sequence=3, attempt_no=1, now_ms=2000),
    ResendRequested(sequence=3, attempt_no=1, now_ms=2000),
    ManualResolved(
        sequence=4,
        resolution=ManualResolution.CANCELLED,
        filled_quantity=Decimal("0.4"),
        exchange_order_id=ORDER_ID,
        note="checked",
        actor="op1",
        actor_kind=ActorKind.OPERATOR,
    ),
)


@pytest.mark.parametrize("event", _EVENTS)
def test_every_event_type_round_trips(event) -> None:
    payload = event_to_payload(event)
    assert payload["type"] == type(event).__name__
    restored = event_from_payload(payload)
    assert restored == event
    if hasattr(event, "filled_quantity"):
        assert isinstance(payload["filled_quantity"], str)
    if hasattr(event, "resolution"):
        assert payload["resolution"] == event.resolution.value
        assert payload["actor_kind"] == event.actor_kind.value


def test_unknown_event_type_raises() -> None:
    with pytest.raises(ValueError, match="unknown event type"):
        event_from_payload({"type": "NotAnEvent", "sequence": 1})


def test_done_leg_round_trips() -> None:
    done = leg_in(LegStatus.DONE)
    payload = leg_to_payload(done)
    restored = leg_from_payload(payload)
    assert restored == done
    assert restored.status is LegStatus.DONE
    assert restored.filled_quantity == Decimal("0")


def test_leg_with_attempts_round_trips() -> None:
    started = apply(
        pending_leg(),
        AttemptStarted(sequence=1, attempt_no=1, not_before_lookup_ms=50, claim_id="claim1"),
    )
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
    payload = leg_to_payload(placed)
    assert isinstance(payload["quantity"], str)
    restored = leg_from_payload(payload)
    assert restored == placed
    assert restored.attempts[0].state is AttemptState.PLACED
    assert restored.status is LegStatus.OPEN


def test_attempt_started_payload_without_claim_id_is_rejected() -> None:
    with pytest.raises(ValueError):
        event_from_payload(
            {
                "type": "AttemptStarted",
                "sequence": 1,
                "attempt_no": 1,
                "not_before_lookup_ms": 50,
            }
        )


def test_payload_rejects_a_float() -> None:
    with pytest.raises(ValueError, match="float"):
        event_from_payload(
            {
                "type": "AdapterPlaced",
                "sequence": 2,
                "attempt_no": 1,
                "order_status": "OPEN",
                "filled_quantity": 0.4,
                "exchange_order_id": ORDER_ID,
            }
        )
    filled = leg_in(LegStatus.OPEN)
    payload = leg_to_payload(filled)
    payload["quantity"] = 1.5
    with pytest.raises(ValueError, match="float"):
        leg_from_payload(payload)
