from decimal import Decimal
from uuid import UUID

import pytest
from pydantic import ValidationError
from tests.engine.helpers import LEG_ID, REQUEST_ID, attempt, pending_leg

from pluri_api.domain.ids import derive_client_order_id
from pluri_api.engine.enums import AttemptState, LegStatus
from pluri_api.engine.models import Action, Attempt, Leg


def test_pending_leg_starts_with_no_attempts() -> None:
    leg = pending_leg()
    assert leg.status is LegStatus.PENDING
    assert leg.attempts == ()
    assert leg.filled_quantity == Decimal("0")
    assert isinstance(leg.quantity, Decimal)


def test_attempt_client_id_must_match_derive() -> None:
    bad = attempt(1, AttemptState.SENDING).model_copy(
        update={"client_order_id": "0" * 32}
    )
    with pytest.raises(ValidationError, match="derive_client_order_id"):
        Leg(
            request_id=REQUEST_ID,
            leg_id=LEG_ID,
            account_ref="acct-1",
            exchange_code="hyperliquid",
            quantity=Decimal("1"),
            status=LegStatus.SENDING,
            filled_quantity=Decimal("0"),
            attempts=(bad,),
        )


def test_attempt_numbers_must_be_consecutive() -> None:
    with pytest.raises(ValidationError, match="1..n"):
        Leg(
            request_id=REQUEST_ID,
            leg_id=LEG_ID,
            account_ref="acct-1",
            exchange_code="hyperliquid",
            quantity=Decimal("1"),
            status=LegStatus.REJECTED,
            filled_quantity=Decimal("0"),
            attempts=(
                attempt(1, AttemptState.REJECTED, reason="no"),
                attempt(3, AttemptState.REJECTED, reason="no"),
            ),
        )


def test_filled_leg_requires_full_quantity() -> None:
    with pytest.raises(ValidationError, match="FILLED requires"):
        Leg(
            request_id=REQUEST_ID,
            leg_id=LEG_ID,
            account_ref="acct-1",
            exchange_code="hyperliquid",
            quantity=Decimal("1"),
            status=LegStatus.FILLED,
            filled_quantity=Decimal("0"),
            attempts=(attempt(1, AttemptState.PLACED, exchange_order_id="oid-1"),),
        )


def test_filled_quantity_cannot_exceed_quantity() -> None:
    with pytest.raises(ValidationError, match="cannot exceed"):
        pending_leg().model_copy(update={"filled_quantity": Decimal("2")}).model_validate(
            {
                **pending_leg().model_dump(),
                "filled_quantity": Decimal("2"),
            }
        )


def test_two_live_attempts_are_rejected() -> None:
    with pytest.raises(ValidationError, match="at most one"):
        Leg(
            request_id=REQUEST_ID,
            leg_id=LEG_ID,
            account_ref="acct-1",
            exchange_code="hyperliquid",
            quantity=Decimal("1"),
            status=LegStatus.SENDING,
            filled_quantity=Decimal("0"),
            attempts=(
                attempt(1, AttemptState.SENDING),
                attempt(2, AttemptState.SENDING),
            ),
        )


def test_live_attempt_must_be_last() -> None:
    with pytest.raises(ValidationError, match="last attempt"):
        Leg(
            request_id=REQUEST_ID,
            leg_id=LEG_ID,
            account_ref="acct-1",
            exchange_code="hyperliquid",
            quantity=Decimal("1"),
            status=LegStatus.REJECTED,
            filled_quantity=Decimal("0"),
            attempts=(
                attempt(1, AttemptState.SENDING),
                attempt(2, AttemptState.REJECTED, reason="no"),
            ),
        )


def test_bool_is_rejected_for_attempt_no_and_version() -> None:
    with pytest.raises(ValidationError):
        Attempt(
            attempt_no=True,  # type: ignore[arg-type]
            client_order_id=derive_client_order_id(REQUEST_ID, LEG_ID, 1),
            state=AttemptState.SENDING,
            not_before_lookup_ms=1,
        )
    with pytest.raises(ValidationError):
        Leg(
            **{
                **pending_leg().model_dump(),
                "version": True,
            }
        )


def test_float_quantity_is_rejected() -> None:
    with pytest.raises(ValidationError):
        Leg(
            **{
                **pending_leg().model_dump(),
                "quantity": 1.5,
            }
        )


def test_action_requires_matching_request_id_and_unique_legs() -> None:
    first = pending_leg()
    with pytest.raises(ValidationError, match="request_id"):
        Action(
            request_id=UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
            legs=(first,),
        )
    with pytest.raises(ValidationError, match="unique"):
        Action(request_id=REQUEST_ID, legs=(first, first))
    with pytest.raises(ValidationError, match="at least one"):
        Action(request_id=REQUEST_ID, legs=())


def test_leg_and_events_are_frozen() -> None:
    leg = pending_leg()
    with pytest.raises(ValidationError):
        leg.status = LegStatus.SENDING  # type: ignore[misc]
