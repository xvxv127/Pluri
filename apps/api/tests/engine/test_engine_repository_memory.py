import pytest
from tests.engine.helpers import (
    LEG_ID,
    REQUEST_ID,
    cancel_spec,
    default_spec,
    pending_leg,
    specs_for_action,
)
from tests.engine.repository_contract import (
    CONTRACT_CHECKS,
    FINGERPRINT,
    NOW,
    USER,
    check_random_sequences_match_fold,
)

from pluri_api.domain.enums import RequestType
from pluri_api.engine.enums import AttemptState, LegStatus
from pluri_api.engine.memory_repository import InMemoryEngineRepository
from pluri_api.engine.models import Action, AttemptStarted
from pluri_api.engine.repository import NotFound
from pluri_api.engine.serialization import event_from_payload


@pytest.fixture
def repo() -> InMemoryEngineRepository:
    return InMemoryEngineRepository()


@pytest.mark.parametrize("check", CONTRACT_CHECKS, ids=lambda item: item.__name__)
async def test_memory_repository_contract(repo: InMemoryEngineRepository, check) -> None:
    await check(repo)


def test_memory_repository_random_sequences_match_fold() -> None:
    check_random_sequences_match_fold(InMemoryEngineRepository)


async def test_snapshot_restore_keeps_committed_sending_leg(
    repo: InMemoryEngineRepository,
) -> None:
    action = Action(request_id=REQUEST_ID, legs=(pending_leg(),))
    await repo.create_action(
        USER,
        action,
        RequestType.OPEN,
        FINGERPRINT,
        NOW,
        specs_for_action(action),
    )
    started = await repo.apply_event(
        LEG_ID,
        AttemptStarted(sequence=1, attempt_no=1, not_before_lookup_ms=50, claim_id="claim1"),
        NOW,
    )
    assert started.status is LegStatus.SENDING
    snapshot = repo.snapshot()
    restarted = InMemoryEngineRepository()
    restarted.restore(snapshot)
    restored = await restarted.get_leg(USER, LEG_ID)
    assert restored == started
    assert restored.attempts[-1].state is AttemptState.SENDING
    events = await restarted.list_events(USER, LEG_ID)
    assert len(events) == 1
    assert event_from_payload(events[0].payload).sequence == 1
    open_attempts = await restarted.list_open_attempts_for_recovery()
    assert len(open_attempts) == 1
    assert open_attempts[0].user_id == USER
    assert open_attempts[0].leg.leg_id == LEG_ID
    with pytest.raises(NotFound):
        await restarted.get_action("other", REQUEST_ID)
    assert await restarted.get_order_spec(USER, LEG_ID) == default_spec()


async def test_inflight_skips_a_non_order_spec(repo: InMemoryEngineRepository) -> None:
    action = Action(request_id=REQUEST_ID, legs=(pending_leg(),))
    await repo.create_action(
        USER,
        action,
        RequestType.OPEN,
        FINGERPRINT,
        NOW,
        specs_for_action(action),
    )
    await repo.apply_event(
        LEG_ID,
        AttemptStarted(sequence=1, attempt_no=1, not_before_lookup_ms=50, claim_id="claim1"),
        NOW,
    )
    repo._specs[LEG_ID] = cancel_spec()
    assert await repo.list_inflight_open_legs("hyperliquid", "acct-1") == []
