"""Postgres engine repository tests. Skip without the CI throwaway database."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal

import pytest
from tests.engine.helpers import (
    LEG_ID,
    OTHER_LEG_ID,
    REQUEST_ID,
    pending_leg,
    with_leg_id,
)
from tests.engine.postgres_db import (
    create_migrated_database,
    drop_database,
    psycopg_module,
    skip_without_test_database,
)
from tests.engine.postgres_db import (
    migrated_database_url as migrated_database_url,
)
from tests.engine.repository_contract import (
    CONTRACT_CHECKS,
    FINGERPRINT,
    NOW,
    USER,
    RepositoryHarness,
    check_random_sequences_match_fold,
)

from pluri_api.domain.enums import RequestType
from pluri_api.engine.enums import AttemptState, LegStatus
from pluri_api.engine.machine import IllegalTransition, fold
from pluri_api.engine.models import Action, AttemptStarted
from pluri_api.engine.postgres_repository import PostgresEngineRepository
from pluri_api.engine.repository import EventConflict, StorageBusy, StorageIntegrityError
from pluri_api.engine.serialization import event_from_payload


def _connect_factory(url: str):
    @asynccontextmanager
    async def connect() -> AsyncIterator[object]:
        psycopg = psycopg_module()
        conn = await psycopg.AsyncConnection.connect(url, prepare_threshold=None)
        try:
            yield conn
        finally:
            await conn.close()

    return connect


def _repo(url: str, **kwargs) -> PostgresEngineRepository:
    return PostgresEngineRepository(_connect_factory(url), **kwargs)


@pytest.fixture
def repo(migrated_database_url: str) -> PostgresEngineRepository:
    return _repo(migrated_database_url)


@pytest.fixture
def harness(migrated_database_url: str) -> RepositoryHarness:
    def restart() -> PostgresEngineRepository:
        return _repo(migrated_database_url)

    return RepositoryHarness(_repo(migrated_database_url), restart)


@pytest.mark.parametrize("check", CONTRACT_CHECKS, ids=lambda item: item.__name__)
async def test_postgres_repository_contract(
    repo: PostgresEngineRepository, check
) -> None:
    await check(repo)


def test_postgres_repository_random_sequences_match_fold() -> None:
    skip_without_test_database()
    created: list[str] = []

    def factory() -> PostgresEngineRepository:
        database, url = create_migrated_database()
        created.append(database)
        return _repo(url)

    try:
        check_random_sequences_match_fold(factory)
    finally:
        for database in created:
            drop_database(database)


async def test_postgres_restart_sees_committed_sending_leg(
    harness: RepositoryHarness,
) -> None:
    repo = harness.repository
    await repo.create_action(
        USER,
        Action(request_id=REQUEST_ID, legs=(pending_leg(),)),
        RequestType.OPEN,
        FINGERPRINT,
        NOW,
    )
    started = await repo.apply_event(
        LEG_ID,
        AttemptStarted(sequence=1, attempt_no=1, not_before_lookup_ms=50),
        NOW,
    )
    assert started.status is LegStatus.SENDING
    restarted = harness.restart()
    restored = await restarted.get_leg(USER, LEG_ID)
    assert restored == started
    assert restored.attempts[-1].state is AttemptState.SENDING
    events = await restarted.list_events(USER, LEG_ID)
    assert len(events) == 1
    assert event_from_payload(events[0].payload).sequence == 1


async def test_postgres_concurrent_different_events_same_sequence(
    migrated_database_url: str,
) -> None:
    first_repo = _repo(migrated_database_url)
    second_repo = _repo(migrated_database_url)
    await first_repo.create_action(
        USER,
        Action(request_id=REQUEST_ID, legs=(pending_leg(),)),
        RequestType.OPEN,
        FINGERPRINT,
        NOW,
    )
    first = AttemptStarted(sequence=1, attempt_no=1, not_before_lookup_ms=50)
    second = AttemptStarted(sequence=1, attempt_no=1, not_before_lookup_ms=99)
    results = await asyncio.gather(
        first_repo.apply_event(LEG_ID, first, NOW),
        second_repo.apply_event(LEG_ID, second, NOW),
        return_exceptions=True,
    )
    wins = [item for item in results if not isinstance(item, BaseException)]
    losses = [item for item in results if isinstance(item, BaseException)]
    assert len(wins) == 1
    assert len(losses) == 1
    assert isinstance(losses[0], (EventConflict, IllegalTransition))
    events = await first_repo.list_events(USER, LEG_ID)
    sequences = [item.sequence for item in events]
    assert sequences == list(range(1, len(sequences) + 1))
    stored = await first_repo.get_leg(USER, LEG_ID)
    initial = pending_leg()
    assert fold(initial, [event_from_payload(item.payload) for item in events]) == stored


async def test_postgres_concurrent_identical_events(
    migrated_database_url: str,
) -> None:
    first_repo = _repo(migrated_database_url)
    second_repo = _repo(migrated_database_url)
    await first_repo.create_action(
        USER,
        Action(request_id=REQUEST_ID, legs=(pending_leg(),)),
        RequestType.OPEN,
        FINGERPRINT,
        NOW,
    )
    event = AttemptStarted(sequence=1, attempt_no=1, not_before_lookup_ms=50)
    first, second = await asyncio.gather(
        first_repo.apply_event(LEG_ID, event, NOW),
        second_repo.apply_event(LEG_ID, event, NOW),
    )
    assert first == second
    assert first.status is LegStatus.SENDING
    assert len(await first_repo.list_events(USER, LEG_ID)) == 1


async def test_postgres_concurrent_create_same_request(
    migrated_database_url: str,
) -> None:
    first_repo = _repo(migrated_database_url)
    second_repo = _repo(migrated_database_url)
    action = Action(request_id=REQUEST_ID, legs=(pending_leg(),))
    first, second = await asyncio.gather(
        first_repo.create_action(USER, action, RequestType.OPEN, FINGERPRINT, NOW),
        second_repo.create_action(USER, action, RequestType.OPEN, FINGERPRINT, NOW),
    )
    created_flags = [first[2], second[2]]
    assert created_flags.count(True) == 1
    assert created_flags.count(False) == 1
    _, stored = await first_repo.get_action(USER, REQUEST_ID)
    assert len(stored.legs) == 1
    assert stored.legs[0].leg_id == LEG_ID


async def test_postgres_apply_failure_leaves_both_tables_untouched(
    migrated_database_url: str,
) -> None:
    repo = _repo(migrated_database_url)
    await repo.create_action(
        USER,
        Action(request_id=REQUEST_ID, legs=(pending_leg(),)),
        RequestType.OPEN,
        FINGERPRINT,
        NOW,
    )
    repo.arm_apply_failure_between_writes()
    with pytest.raises(RuntimeError, match="injected apply failure"):
        await repo.apply_event(
            LEG_ID,
            AttemptStarted(sequence=1, attempt_no=1, not_before_lookup_ms=50),
            NOW,
        )
    psycopg = psycopg_module()
    other = psycopg.connect(migrated_database_url)
    try:
        leg_row = other.execute(
            "SELECT status, version, last_sequence FROM engine_legs WHERE leg_id = %s",
            (str(LEG_ID),),
        ).fetchone()
        event_count = other.execute("SELECT count(*) FROM engine_events").fetchone()[0]
    finally:
        other.close()
    assert leg_row == ("PENDING", 0, 0)
    assert event_count == 0


async def test_postgres_recovery_after_write_ahead_crash(
    harness: RepositoryHarness,
) -> None:
    repo = harness.repository
    await repo.create_action(
        USER,
        Action(request_id=REQUEST_ID, legs=(pending_leg(),)),
        RequestType.OPEN,
        FINGERPRINT,
        NOW,
    )
    started = await repo.apply_event(
        LEG_ID,
        AttemptStarted(sequence=1, attempt_no=1, not_before_lookup_ms=50),
        NOW,
    )
    assert started.status is LegStatus.SENDING
    restarted = harness.restart()
    found = await restarted.list_open_attempts_for_recovery()
    assert len(found) == 1
    assert found[0].user_id == USER
    assert found[0].request_id == REQUEST_ID
    assert found[0].leg.leg_id == LEG_ID
    assert found[0].leg.attempts[-1].state is AttemptState.SENDING


async def test_postgres_legs_return_in_position_order(
    repo: PostgresEngineRepository,
) -> None:
    second = with_leg_id(pending_leg(), OTHER_LEG_ID)
    await repo.create_action(
        USER,
        Action(request_id=REQUEST_ID, legs=(pending_leg(), second)),
        RequestType.OPEN,
        FINGERPRINT,
        NOW,
    )
    _, stored = await repo.get_action(USER, REQUEST_ID)
    assert [leg.leg_id for leg in stored.legs] == [LEG_ID, OTHER_LEG_ID]


async def test_postgres_lock_timeout_raises_storage_busy(
    migrated_database_url: str,
) -> None:
    repo = _repo(migrated_database_url, lock_timeout_s=1)
    await repo.create_action(
        USER,
        Action(request_id=REQUEST_ID, legs=(pending_leg(),)),
        RequestType.OPEN,
        FINGERPRINT,
        NOW,
    )
    psycopg = psycopg_module()
    holder = await psycopg.AsyncConnection.connect(
        migrated_database_url, prepare_threshold=None
    )
    try:
        async with holder.transaction():
            await holder.execute(
                "SELECT leg_id FROM engine_legs WHERE leg_id = %s FOR UPDATE",
                (LEG_ID,),
            )
            with pytest.raises(StorageBusy) as caught:
                await repo.apply_event(
                    LEG_ID,
                    AttemptStarted(sequence=1, attempt_no=1, not_before_lookup_ms=50),
                    NOW,
                )
            assert caught.value.code == "storage_busy"
            assert str(caught.value) == "storage is busy"
    finally:
        await holder.close()


async def test_postgres_integrity_error_hides_user_and_payload(
    migrated_database_url: str,
) -> None:
    repo = _repo(migrated_database_url)
    await repo.create_action(
        USER,
        Action(request_id=REQUEST_ID, legs=(pending_leg(),)),
        RequestType.OPEN,
        FINGERPRINT,
        NOW,
    )
    psycopg = psycopg_module()
    other = psycopg.connect(migrated_database_url)
    try:
        other.execute("ALTER TABLE engine_legs DISABLE TRIGGER engine_legs_before_update")
        other.execute("ALTER TABLE engine_legs DISABLE TRIGGER engine_legs_log_matches")
        other.execute(
            """
            UPDATE engine_legs
            SET leg = jsonb_set(leg, '{quantity}', '1.25'::jsonb)
            WHERE leg_id = %s
            """,
            (str(LEG_ID),),
        )
        other.commit()
    finally:
        other.close()
    with pytest.raises(StorageIntegrityError) as caught:
        await repo.get_leg(USER, LEG_ID)
    message = str(caught.value)
    assert message == "storage integrity check failed"
    assert USER not in message
    assert FINGERPRINT not in message
    assert "1.25" not in message
    assert str(LEG_ID) not in message


async def test_postgres_decimal_quantity_round_trips_as_decimal(
    repo: PostgresEngineRepository,
) -> None:
    await repo.create_action(
        USER,
        Action(request_id=REQUEST_ID, legs=(pending_leg(quantity=Decimal("0.4")),)),
        RequestType.OPEN,
        FINGERPRINT,
        NOW,
    )
    stored = await repo.get_leg(USER, LEG_ID)
    assert stored.quantity == Decimal("0.4")
    assert isinstance(stored.quantity, Decimal)
    assert not isinstance(stored.quantity, float)
