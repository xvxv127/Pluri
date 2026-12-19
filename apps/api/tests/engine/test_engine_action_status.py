import pytest
from tests.engine.helpers import OTHER_LEG_ID, action_with, leg_in, pending_leg, with_leg_id

from pluri_api.engine.enums import ActionStatus, LegStatus
from pluri_api.engine.machine import derive_action_status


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


def test_cancelled_with_partial_fill_and_no_filled_leg_is_failed() -> None:
    action = action_with(leg_in(LegStatus.CANCELLED, filled="0.4"))
    assert derive_action_status(action) is ActionStatus.FAILED
