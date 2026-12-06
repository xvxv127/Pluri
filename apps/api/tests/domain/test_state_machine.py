import pytest

from pluri_api.domain.state_machine import (
    InvalidTransition,
    LegStatus,
    RequestStatus,
    derive_request_status,
    is_terminal,
    transition,
)

_ALLOWED = {
    LegStatus.PENDING: {LegStatus.VALIDATED, LegStatus.FAILED},
    LegStatus.VALIDATED: {LegStatus.SUBMITTING, LegStatus.FAILED},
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
}

_TERMINAL = {
    LegStatus.REJECTED,
    LegStatus.FILLED,
    LegStatus.CANCELLED,
    LegStatus.EXPIRED,
    LegStatus.FAILED,
}
_FAILURES = {
    LegStatus.FAILED,
    LegStatus.REJECTED,
    LegStatus.CANCELLED,
    LegStatus.EXPIRED,
}
_FILLS = {LegStatus.FILLED, LegStatus.PARTIALLY_FILLED}


def _expected_request(statuses: tuple[LegStatus, ...]) -> RequestStatus:
    if all(status is LegStatus.FILLED for status in statuses):
        return RequestStatus.ALL_FILLED
    if all(status in _FAILURES for status in statuses):
        return RequestStatus.ALL_FAILED
    has_fill = any(status in _FILLS for status in statuses)
    has_failure = any(status in _FAILURES for status in statuses)
    settled = all(status in _FILLS or status in _FAILURES for status in statuses)
    if has_fill and has_failure and settled:
        return RequestStatus.PARTIAL
    return RequestStatus.IN_PROGRESS


@pytest.mark.parametrize("current", list(LegStatus))
@pytest.mark.parametrize("new", list(LegStatus))
def test_every_transition(current: LegStatus, new: LegStatus) -> None:
    if new in _ALLOWED.get(current, set()):
        assert transition(current, new) is new
    else:
        with pytest.raises(InvalidTransition) as caught:
            transition(current, new)
        assert caught.value.current is current
        assert caught.value.new is new
        assert caught.value.code == "invalid_transition"


@pytest.mark.parametrize("status", list(LegStatus))
def test_terminal_states_have_no_exits(status: LegStatus) -> None:
    assert is_terminal(status) is (status in _TERMINAL)
    if status in _TERMINAL:
        assert _ALLOWED.get(status, set()) == set()
        for target in LegStatus:
            with pytest.raises(InvalidTransition):
                transition(status, target)


def test_request_status_table() -> None:
    cases: list[tuple[tuple[LegStatus, ...], RequestStatus]] = []
    for status in LegStatus:
        cases.append(((status,), _expected_request((status,))))
    for left in LegStatus:
        for right in LegStatus:
            pair = (left, right)
            cases.append((pair, _expected_request(pair)))
    cases.extend(
        [
            ((LegStatus.FILLED, LegStatus.FILLED, LegStatus.FILLED), RequestStatus.ALL_FILLED),
            ((LegStatus.FAILED, LegStatus.REJECTED, LegStatus.EXPIRED), RequestStatus.ALL_FAILED),
            ((LegStatus.FILLED, LegStatus.FAILED, LegStatus.CANCELLED), RequestStatus.PARTIAL),
            (
                (LegStatus.PARTIALLY_FILLED, LegStatus.FILLED, LegStatus.CANCELLED),
                RequestStatus.PARTIAL,
            ),
            ((LegStatus.OPEN, LegStatus.FILLED, LegStatus.FAILED), RequestStatus.IN_PROGRESS),
            ((LegStatus.PARTIALLY_FILLED, LegStatus.PARTIALLY_FILLED), RequestStatus.IN_PROGRESS),
        ]
    )
    for statuses, expected in cases:
        assert derive_request_status(statuses) is expected


def test_request_status_requires_a_leg() -> None:
    with pytest.raises(ValueError):
        derive_request_status([])
