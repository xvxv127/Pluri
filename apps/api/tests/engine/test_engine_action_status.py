import pytest
from tests.engine.helpers import OTHER_LEG_ID, action_with, leg_in, pending_leg, with_leg_id

from pluri_api.engine.enums import ActionStatus, ActorKind, LegStatus, ManualResolution
from pluri_api.engine.machine import apply, derive_action_status
from pluri_api.engine.models import LookupRejected, ManualResolved


def _pair(left: LegStatus, right: LegStatus):
    return action_with(leg_in(left), with_leg_id(leg_in(right), OTHER_LEG_ID))


def test_all_pending_is_pending() -> None:
    action = action_with(pending_leg(), pending_leg(leg_id=OTHER_LEG_ID))
    assert derive_action_status(action) is ActionStatus.PENDING


def test_any_needs_review_is_needs_attention() -> None:
    action = _pair(LegStatus.NEEDS_REVIEW, LegStatus.FILLED)
    assert derive_action_status(action) is ActionStatus.NEEDS_ATTENTION


@pytest.mark.parametrize(
    "status",
    [
        LegStatus.SENDING,
        LegStatus.UNCLEAR,
        LegStatus.OPEN,
        LegStatus.PARTIALLY_FILLED,
    ],
)
def test_working_leg_is_in_progress(status: LegStatus) -> None:
    action = action_with(leg_in(status), pending_leg(leg_id=OTHER_LEG_ID))
    assert derive_action_status(action) is ActionStatus.IN_PROGRESS


def test_pending_with_another_started_is_in_progress() -> None:
    started = action_with(pending_leg(), with_leg_id(leg_in(LegStatus.SENDING), OTHER_LEG_ID))
    assert derive_action_status(started) is ActionStatus.IN_PROGRESS
    mixed_done = action_with(
        pending_leg(leg_id=OTHER_LEG_ID),
        leg_in(LegStatus.REJECTED),
    )
    assert derive_action_status(mixed_done) is ActionStatus.IN_PROGRESS


def test_all_filled_is_completed() -> None:
    action = _pair(LegStatus.FILLED, LegStatus.FILLED)
    assert derive_action_status(action) is ActionStatus.COMPLETED


def test_all_done_is_completed() -> None:
    action = _pair(LegStatus.DONE, LegStatus.DONE)
    assert derive_action_status(action) is ActionStatus.COMPLETED


def test_done_plus_filled_is_completed() -> None:
    action = _pair(LegStatus.DONE, LegStatus.FILLED)
    assert derive_action_status(action) is ActionStatus.COMPLETED


def test_done_plus_failed_is_completed_with_failures() -> None:
    action = _pair(LegStatus.DONE, LegStatus.REJECTED)
    assert derive_action_status(action) is ActionStatus.COMPLETED_WITH_FAILURES
    assert all(leg.filled_quantity == 0 for leg in action.legs)


def test_done_is_not_treated_as_a_partial_fill() -> None:
    action = action_with(leg_in(LegStatus.DONE))
    assert action.legs[0].filled_quantity == 0
    assert derive_action_status(action) is ActionStatus.COMPLETED


def test_filled_plus_other_terminal_is_completed_with_failures() -> None:
    action = _pair(LegStatus.FILLED, LegStatus.CANCELLED)
    assert derive_action_status(action) is ActionStatus.COMPLETED_WITH_FAILURES
    skipped = _pair(LegStatus.FILLED, LegStatus.SKIPPED_INVALID)
    assert derive_action_status(skipped) is ActionStatus.COMPLETED_WITH_FAILURES


@pytest.mark.parametrize(
    "status",
    [
        LegStatus.SKIPPED_INVALID,
        LegStatus.REJECTED,
        LegStatus.NOT_PLACED,
        LegStatus.CANCELLED,
        LegStatus.FAILED_NOT_SENT,
    ],
)
def test_all_terminal_without_fill_is_failed(status: LegStatus) -> None:
    action = _pair(status, status)
    assert derive_action_status(action) is ActionStatus.FAILED


_TERMINAL = (
    LegStatus.SKIPPED_INVALID,
    LegStatus.FILLED,
    LegStatus.DONE,
    LegStatus.REJECTED,
    LegStatus.NOT_PLACED,
    LegStatus.CANCELLED,
    LegStatus.FAILED_NOT_SENT,
)
_SUCCESS = {LegStatus.FILLED, LegStatus.DONE}


@pytest.mark.parametrize("left", _TERMINAL)
@pytest.mark.parametrize("right", _TERMINAL)
def test_every_terminal_status_pair_derives_action_status(
    left: LegStatus, right: LegStatus
) -> None:
    action = _pair(left, right)
    result = derive_action_status(action)
    if left in _SUCCESS and right in _SUCCESS:
        assert result is ActionStatus.COMPLETED
    elif any(
        leg.status in _SUCCESS or leg.filled_quantity > 0 for leg in action.legs
    ):
        assert result is ActionStatus.COMPLETED_WITH_FAILURES
    else:
        assert result is ActionStatus.FAILED


def test_cancelled_with_partial_fill_and_no_filled_leg_is_completed_with_failures() -> None:
    action = action_with(
        leg_in(LegStatus.CANCELLED, filled="0.4"),
        with_leg_id(leg_in(LegStatus.REJECTED), OTHER_LEG_ID),
    )
    assert derive_action_status(action) is ActionStatus.COMPLETED_WITH_FAILURES


def test_only_cancelled_leg_with_partial_fill_is_completed_with_failures() -> None:
    action = action_with(leg_in(LegStatus.CANCELLED, filled="0.4"))
    assert derive_action_status(action) is ActionStatus.COMPLETED_WITH_FAILURES


def test_lookup_rejected_leg_is_failed_without_fill() -> None:
    unclear = leg_in(LegStatus.UNCLEAR)
    rejected = apply(
        unclear, LookupRejected(sequence=3, attempt_no=1, reason="RejectedOnLookup")
    )
    assert rejected.status is LegStatus.REJECTED
    assert derive_action_status(action_with(rejected)) is ActionStatus.FAILED


def test_manual_resolved_filled_leg_is_completed() -> None:
    review = leg_in(LegStatus.NEEDS_REVIEW)
    resolved = apply(
        review,
        ManualResolved(
            sequence=review.last_sequence + 1,
            resolution=ManualResolution.FILLED,
            filled_quantity=review.quantity,
            note="checked",
            actor="op1",
            actor_kind=ActorKind.OPERATOR,
        ),
    )
    assert resolved.status is LegStatus.FILLED
    assert derive_action_status(action_with(resolved)) is ActionStatus.COMPLETED
