from pluri_api.engine.enums import (
    ActionStatus,
    ActorKind,
    AttemptState,
    LegStatus,
    ManualResolution,
)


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
        LegStatus.DONE,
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


def test_engine_manual_resolution_values() -> None:
    assert list(ManualResolution) == [
        ManualResolution.FILLED,
        ManualResolution.CANCELLED,
        ManualResolution.NOT_PLACED,
        ManualResolution.OPERATION_DONE,
    ]


def test_engine_actor_kind_values() -> None:
    assert list(ActorKind) == [
        ActorKind.OPERATOR,
        ActorKind.USER,
    ]
