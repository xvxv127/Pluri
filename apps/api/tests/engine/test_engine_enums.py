from pluri_api.engine.enums import ActionStatus, AttemptState, LegStatus


def test_engine_leg_status_values() -> None:
    assert list(LegStatus) == [
        LegStatus.PENDING,
        LegStatus.SKIPPED_INVALID,
        LegStatus.SENDING,
        LegStatus.OPEN,
        LegStatus.PARTIALLY_FILLED,
        LegStatus.FILLED,
        LegStatus.REJECTED,
        LegStatus.UNCLEAR,
        LegStatus.NOT_PLACED,
        LegStatus.CANCELLED,
        LegStatus.FAILED_NOT_SENT,
        LegStatus.NEEDS_REVIEW,
    ]


def test_engine_attempt_state_values() -> None:
    assert list(AttemptState) == [
        AttemptState.SENDING,
        AttemptState.PLACED,
        AttemptState.REJECTED,
        AttemptState.UNCLEAR,
        AttemptState.NOT_PLACED,
        AttemptState.NOT_SENT,
    ]


def test_engine_action_status_values() -> None:
    assert list(ActionStatus) == [
        ActionStatus.PENDING,
        ActionStatus.IN_PROGRESS,
        ActionStatus.COMPLETED,
        ActionStatus.COMPLETED_WITH_FAILURES,
        ActionStatus.FAILED,
        ActionStatus.NEEDS_ATTENTION,
    ]
