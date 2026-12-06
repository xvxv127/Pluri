from decimal import Decimal
from types import MappingProxyType

import pytest

from pluri_api.domain.state_machine import (
    ALLOWED_TRANSITIONS,
    TERMINAL_STATUSES,
    InvalidTransition,
    LegOutcome,
    LegStatus,
    RequestStatus,
    derive_request_status,
    fill_needs_attention,
    is_terminal,
    transition,
)

_ALLOWED = {
    LegStatus.PENDING: {LegStatus.VALIDATED, LegStatus.CANCELLED, LegStatus.FAILED},
    LegStatus.VALIDATED: {LegStatus.SUBMITTING, LegStatus.CANCELLED, LegStatus.FAILED},
    LegStatus.SUBMITTING: {
        LegStatus.ACCEPTED,
        LegStatus.REJECTED,
        LegStatus.UNKNOWN,
        LegStatus.FAILED,
    },
    LegStatus.ACCEPTED: {
        LegStatus.OPEN,
        LegStatus.PARTIALLY_FILLED,
        LegStatus.FILLED,
        LegStatus.CANCELLED,
        LegStatus.EXPIRED,
        LegStatus.REJECTED,
    },
    LegStatus.UNKNOWN: {
        LegStatus.ACCEPTED,
        LegStatus.OPEN,
        LegStatus.PARTIALLY_FILLED,
        LegStatus.FILLED,
        LegStatus.REJECTED,
        LegStatus.CANCELLED,
        LegStatus.EXPIRED,
        LegStatus.FAILED,
    },
    LegStatus.OPEN: {
        LegStatus.PARTIALLY_FILLED,
        LegStatus.FILLED,
        LegStatus.CANCELLED,
        LegStatus.EXPIRED,
    },
    LegStatus.PARTIALLY_FILLED: {
        LegStatus.PARTIALLY_FILLED,
        LegStatus.FILLED,
        LegStatus.CANCELLED,
        LegStatus.EXPIRED,
    },
    LegStatus.REJECTED: set(),
    LegStatus.FILLED: set(),
    LegStatus.CANCELLED: set(),
    LegStatus.EXPIRED: set(),
    LegStatus.FAILED: set(),
}

_TERMINAL = {
    LegStatus.REJECTED,
    LegStatus.FILLED,
    LegStatus.CANCELLED,
    LegStatus.EXPIRED,
    LegStatus.FAILED,
}
_ATTENTION = {
    LegStatus.REJECTED,
    LegStatus.FAILED,
    LegStatus.CANCELLED,
    LegStatus.EXPIRED,
}
_TERMINAL_LIST = (
    LegStatus.REJECTED,
    LegStatus.FILLED,
    LegStatus.CANCELLED,
    LegStatus.EXPIRED,
    LegStatus.FAILED,
)


def _leg(status: LegStatus, quantity: str = "0") -> LegOutcome:
    if status is LegStatus.FILLED and Decimal(quantity) <= 0:
        quantity = "1"
    return LegOutcome(status, Decimal(quantity))


def _expected(legs: tuple[LegOutcome, ...]) -> tuple[RequestStatus, bool]:
    if any(not is_terminal(leg.status) for leg in legs):
        return RequestStatus.IN_PROGRESS, False
    if all(leg.status is LegStatus.FILLED for leg in legs):
        return RequestStatus.ALL_FILLED, True
    if not any(leg.filled_quantity > 0 for leg in legs):
        return RequestStatus.ALL_FAILED, True
    return RequestStatus.PARTIAL, True


@pytest.mark.parametrize("current", list(LegStatus))
@pytest.mark.parametrize("new", list(LegStatus))
def test_every_transition(current: LegStatus, new: LegStatus) -> None:
    if new in _ALLOWED[current]:
        assert transition(current, new) is new
    else:
        with pytest.raises(InvalidTransition) as caught:
            transition(current, new)
        assert caught.value.current is current
        assert caught.value.new is new
        assert caught.value.code == "invalid_transition"


def test_transition_table_matches_exactly() -> None:
    assert isinstance(ALLOWED_TRANSITIONS, MappingProxyType)
    assert set(ALLOWED_TRANSITIONS) == set(LegStatus)
    actual = {status: set(targets) for status, targets in ALLOWED_TRANSITIONS.items()}
    assert actual == _ALLOWED
    assert set(TERMINAL_STATUSES) == _TERMINAL
    with pytest.raises(TypeError):
        ALLOWED_TRANSITIONS[LegStatus.PENDING] = frozenset()  # type: ignore[index]


@pytest.mark.parametrize("status", list(LegStatus))
def test_terminal_states_have_no_exits(status: LegStatus) -> None:
    assert is_terminal(status) is (status in _TERMINAL)
    if status in _TERMINAL:
        assert set(ALLOWED_TRANSITIONS[status]) == set()
        for target in LegStatus:
            with pytest.raises(InvalidTransition):
                transition(status, target)


@pytest.mark.parametrize(
    ("current", "new"),
    [
        (LegStatus.PENDING, LegStatus.CANCELLED),
        (LegStatus.VALIDATED, LegStatus.CANCELLED),
    ],
)
def test_abort_before_submission(current: LegStatus, new: LegStatus) -> None:
    assert transition(current, new) is LegStatus.CANCELLED


def test_request_status_table() -> None:
    cases: list[tuple[LegOutcome, ...]] = []
    for status in LegStatus:
        cases.append((_leg(status),))
    for left in LegStatus:
        for right in LegStatus:
            cases.append((_leg(left), _leg(right)))
    cases.extend(
        [
            (_leg(LegStatus.FILLED), _leg(LegStatus.FILLED), _leg(LegStatus.FILLED)),
            (_leg(LegStatus.FAILED), _leg(LegStatus.REJECTED), _leg(LegStatus.EXPIRED)),
            (_leg(LegStatus.FILLED), _leg(LegStatus.FAILED), _leg(LegStatus.CANCELLED)),
            (
                _leg(LegStatus.PARTIALLY_FILLED, "0.4"),
                _leg(LegStatus.FILLED),
                _leg(LegStatus.CANCELLED),
            ),
            (_leg(LegStatus.OPEN), _leg(LegStatus.FILLED), _leg(LegStatus.FAILED)),
            (_leg(LegStatus.PARTIALLY_FILLED, "0.2"), _leg(LegStatus.PARTIALLY_FILLED, "0.2")),
        ]
    )
    for legs in cases:
        result = derive_request_status(legs)
        status, final = _expected(legs)
        assert result.status is status
        assert result.is_final is final


def test_terminal_outcome_combinations() -> None:
    quantities = {
        status: ("1",) if status is LegStatus.FILLED else ("0", "0.25")
        for status in _TERMINAL_LIST
    }
    for left in _TERMINAL_LIST:
        for right in _TERMINAL_LIST:
            for left_qty in quantities[left]:
                for right_qty in quantities[right]:
                    legs = (_leg(left, left_qty), _leg(right, right_qty))
                    result = derive_request_status(legs)
                    status, final = _expected(legs)
                    assert result.status is status
                    assert result.is_final is final
                    assert final is True


def test_cancelled_or_expired_with_a_partial_fill_is_partial() -> None:
    cancelled = derive_request_status((_leg(LegStatus.CANCELLED, "0.5"),))
    expired = derive_request_status(
        (_leg(LegStatus.EXPIRED, "0.1"), _leg(LegStatus.CANCELLED, "0"))
    )
    assert cancelled.status is RequestStatus.PARTIAL
    assert cancelled.is_final is True
    assert expired.status is RequestStatus.PARTIAL
    assert expired.is_final is True


def test_partial_fill_plus_failure_is_still_in_progress() -> None:
    result = derive_request_status(
        (_leg(LegStatus.PARTIALLY_FILLED, "0.4"), _leg(LegStatus.FAILED, "0"))
    )
    assert result.status is RequestStatus.IN_PROGRESS
    assert result.is_final is False


def test_all_cancelled_with_no_fills_is_all_failed() -> None:
    result = derive_request_status(
        (_leg(LegStatus.CANCELLED, "0"), _leg(LegStatus.CANCELLED, "0"))
    )
    assert result.status is RequestStatus.ALL_FAILED
    assert result.is_final is True


def test_filled_with_zero_quantity_raises() -> None:
    with pytest.raises(ValueError, match="greater than zero"):
        LegOutcome(LegStatus.FILLED, Decimal("0"))


def test_late_fill_on_a_failed_leg_is_allowed() -> None:
    leg = LegOutcome(LegStatus.FAILED, Decimal("0.2"))
    assert leg.filled_quantity == Decimal("0.2")
    result = derive_request_status((leg,))
    assert result.status is RequestStatus.PARTIAL
    assert result.is_final is True


def test_request_status_requires_a_leg() -> None:
    with pytest.raises(ValueError):
        derive_request_status(())


def test_filled_quantity_rejects_a_float() -> None:
    with pytest.raises(TypeError):
        LegOutcome(LegStatus.OPEN, 1.5)  # type: ignore[arg-type]


@pytest.mark.parametrize("status", list(LegStatus))
def test_fill_needs_attention_for_every_status(status: LegStatus) -> None:
    assert fill_needs_attention(status) is (status in _ATTENTION)
