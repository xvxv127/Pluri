"""Schema tests against the CI throwaway Postgres. Raw SQL only. No repository."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest

_URL = os.environ.get("PLURI_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    not _URL,
    reason=(
        "PLURI_TEST_DATABASE_URL is not set; schema tests need the CI throwaway Postgres"
    ),
)

_REPO_ROOT = Path(__file__).resolve().parents[3]
_MIGRATIONS = _REPO_ROOT / "supabase" / "migrations"


def _migration_sql() -> str:
    files = sorted(_MIGRATIONS.glob("*_engine_schema.sql"))
    assert len(files) == 1, "exactly one engine schema migration is required"
    return files[0].read_text(encoding="utf-8")


def _psycopg():
    return pytest.importorskip("psycopg")


@pytest.fixture
def db() -> Iterator[object]:
    psycopg = _psycopg()
    schema = "engine_test_" + uuid4().hex
    conn = psycopg.connect(_URL)
    try:
        conn.execute(f'CREATE SCHEMA "{schema}"')
        conn.execute(f'SET search_path TO "{schema}"')
        conn.execute(_migration_sql())
        conn.commit()
        yield conn
    finally:
        conn.rollback()
        conn.execute("SET search_path TO public")
        conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        conn.commit()
        conn.close()


def _ids() -> tuple[str, str, str]:
    return "user-1", str(uuid4()), str(uuid4())


def _insert_action(conn, user_id: str, request_id: str) -> None:
    conn.execute(
        """
        INSERT INTO engine_actions (
            user_id, request_id, kind, request_fingerprint, created_ms
        ) VALUES (%s, %s, 'OPEN', 'fp-1', 1000)
        """,
        (user_id, request_id),
    )


def _insert_leg(conn, user_id: str, request_id: str, leg_id: str) -> None:
    conn.execute(
        """
        INSERT INTO engine_legs (
            leg_id, user_id, request_id, account_ref, exchange_code,
            status, version, last_sequence, last_attempt_state, leg, initial_leg
        ) VALUES (
            %s, %s, %s, 'acct-1', 'hyperliquid',
            'PENDING', 0, 0, NULL, '{}'::jsonb, '{}'::jsonb
        )
        """,
        (leg_id, user_id, request_id),
    )


def _seed(conn) -> tuple[str, str, str]:
    user_id, request_id, leg_id = _ids()
    _insert_action(conn, user_id, request_id)
    _insert_leg(conn, user_id, request_id, leg_id)
    conn.commit()
    return user_id, request_id, leg_id


def _advance_leg(
    conn,
    leg_id: str,
    *,
    status: str = "SENDING",
    version: int = 1,
    sequence: int = 1,
    attempt_state: str | None = "SENDING",
) -> None:
    conn.execute(
        """
        UPDATE engine_legs
        SET status = %s,
            version = %s,
            last_sequence = %s,
            last_attempt_state = %s,
            leg = '{"n": 1}'::jsonb
        WHERE leg_id = %s
        """,
        (status, version, sequence, attempt_state, leg_id),
    )


def _insert_event(
    conn,
    leg_id: str,
    *,
    sequence: int = 1,
    status: str = "SENDING",
    version: int = 1,
) -> None:
    conn.execute(
        """
        INSERT INTO engine_events (
            leg_id, sequence, event_type, payload, recorded_ms,
            resulting_status, resulting_version
        ) VALUES (%s, %s, 'AttemptStarted', '{}'::jsonb, 1000, %s, %s)
        """,
        (leg_id, sequence, status, version),
    )


def test_tables_and_constraints_exist(db) -> None:
    rows = db.execute(
        """
        SELECT tablename
        FROM pg_tables
        WHERE schemaname = current_schema()
        ORDER BY tablename
        """
    ).fetchall()
    assert [row[0] for row in rows] == ["engine_actions", "engine_events", "engine_legs"]
    constraints = {
        row[0]
        for row in db.execute(
            """
            SELECT conname
            FROM pg_constraint
            WHERE connamespace = current_schema()::regnamespace
            """
        ).fetchall()
    }
    assert "engine_actions_pkey" in constraints
    assert "engine_legs_pkey" in constraints
    assert "engine_events_pkey" in constraints
    assert "engine_legs_action_fk" in constraints
    assert "engine_events_leg_fk" in constraints
    indexes = {
        row[0]
        for row in db.execute(
            """
            SELECT indexname
            FROM pg_indexes
            WHERE schemaname = current_schema()
            """
        ).fetchall()
    }
    assert "engine_legs_user_request_idx" in indexes
    assert "engine_legs_open_attempt_idx" in indexes


def test_duplicate_action_key_is_rejected(db) -> None:
    psycopg = _psycopg()
    user_id, request_id, _leg_id = _seed(db)
    with pytest.raises(psycopg.Error):
        _insert_action(db, user_id, request_id)
        db.commit()
    db.rollback()


def test_duplicate_event_sequence_is_rejected(db) -> None:
    psycopg = _psycopg()
    _user_id, _request_id, leg_id = _seed(db)
    _advance_leg(db, leg_id)
    _insert_event(db, leg_id)
    db.commit()
    with pytest.raises(psycopg.Error):
        _insert_event(db, leg_id)
        db.commit()
    db.rollback()


def test_invalid_status_and_attempt_state_are_rejected(db) -> None:
    psycopg = _psycopg()
    user_id, request_id, _leg_id = _ids()
    _insert_action(db, user_id, request_id)
    db.commit()
    with pytest.raises(psycopg.Error):
        db.execute(
            """
            INSERT INTO engine_legs (
                leg_id, user_id, request_id, account_ref, exchange_code,
                status, version, last_sequence, last_attempt_state, leg, initial_leg
            ) VALUES (
                %s, %s, %s, 'acct-1', 'hyperliquid',
                'NOT_A_STATUS', 0, 0, NULL, '{}'::jsonb, '{}'::jsonb
            )
            """,
            (str(uuid4()), user_id, request_id),
        )
        db.commit()
    db.rollback()
    with pytest.raises(psycopg.Error):
        db.execute(
            """
            INSERT INTO engine_legs (
                leg_id, user_id, request_id, account_ref, exchange_code,
                status, version, last_sequence, last_attempt_state, leg, initial_leg
            ) VALUES (
                %s, %s, %s, 'acct-1', 'hyperliquid',
                'PENDING', 0, 0, 'LIVE', '{}'::jsonb, '{}'::jsonb
            )
            """,
            (str(uuid4()), user_id, request_id),
        )
        db.commit()
    db.rollback()


def test_events_update_delete_and_truncate_are_rejected(db) -> None:
    psycopg = _psycopg()
    _user_id, _request_id, leg_id = _seed(db)
    _advance_leg(db, leg_id)
    _insert_event(db, leg_id)
    db.commit()
    with pytest.raises(psycopg.Error, match="append-only"):
        db.execute("UPDATE engine_events SET recorded_ms = 2 WHERE leg_id = %s", (leg_id,))
        db.commit()
    db.rollback()
    with pytest.raises(psycopg.Error, match="append-only"):
        db.execute("DELETE FROM engine_events WHERE leg_id = %s", (leg_id,))
        db.commit()
    db.rollback()
    with pytest.raises(psycopg.Error, match="append-only"):
        db.execute("TRUNCATE engine_events")
        db.commit()
    db.rollback()


def test_legs_update_must_advance_sequence_and_version_by_one(db) -> None:
    psycopg = _psycopg()
    _user_id, _request_id, leg_id = _seed(db)
    with pytest.raises(psycopg.Error, match="exactly 1"):
        _advance_leg(db, leg_id, sequence=2, version=1)
        db.commit()
    db.rollback()
    with pytest.raises(psycopg.Error, match="exactly 1"):
        _advance_leg(db, leg_id, sequence=1, version=2)
        db.commit()
    db.rollback()
    with pytest.raises(psycopg.Error, match="exactly 1"):
        db.execute(
            "UPDATE engine_legs SET leg = '{\"n\": 1}'::jsonb WHERE leg_id = %s",
            (leg_id,),
        )
        db.commit()
    db.rollback()


def test_legs_immutable_columns_cannot_change(db) -> None:
    psycopg = _psycopg()
    _user_id, _request_id, leg_id = _seed(db)
    with pytest.raises(psycopg.Error, match="immutable"):
        db.execute(
            """
            UPDATE engine_legs
            SET account_ref = 'acct-2', version = 1, last_sequence = 1
            WHERE leg_id = %s
            """,
            (leg_id,),
        )
        db.commit()
    db.rollback()


def test_legs_delete_is_rejected(db) -> None:
    psycopg = _psycopg()
    _user_id, _request_id, leg_id = _seed(db)
    with pytest.raises(psycopg.Error, match="cannot be deleted"):
        db.execute("DELETE FROM engine_legs WHERE leg_id = %s", (leg_id,))
        db.commit()
    db.rollback()


def test_actions_update_and_delete_are_rejected(db) -> None:
    psycopg = _psycopg()
    user_id, request_id, _leg_id = _seed(db)
    with pytest.raises(psycopg.Error, match="immutable"):
        db.execute(
            "UPDATE engine_actions SET kind = 'CLOSE' WHERE user_id = %s AND request_id = %s",
            (user_id, request_id),
        )
        db.commit()
    db.rollback()
    with pytest.raises(psycopg.Error, match="immutable"):
        db.execute(
            "DELETE FROM engine_actions WHERE user_id = %s AND request_id = %s",
            (user_id, request_id),
        )
        db.commit()
    db.rollback()


def test_deleting_an_action_that_has_legs_is_rejected(db) -> None:
    psycopg = _psycopg()
    user_id, request_id, _leg_id = _seed(db)
    with pytest.raises(psycopg.Error):
        db.execute(
            "DELETE FROM engine_actions WHERE user_id = %s AND request_id = %s",
            (user_id, request_id),
        )
        db.commit()
    db.rollback()


def test_deferred_trigger_rejects_leg_update_without_event(db) -> None:
    psycopg = _psycopg()
    _user_id, _request_id, leg_id = _seed(db)
    _advance_leg(db, leg_id)
    with pytest.raises(psycopg.Error, match="must match the engine_events"):
        db.commit()
    db.rollback()


def test_deferred_trigger_accepts_matching_event_in_same_transaction(db) -> None:
    _user_id, _request_id, leg_id = _seed(db)
    _advance_leg(db, leg_id)
    _insert_event(db, leg_id)
    db.commit()
    row = db.execute(
        "SELECT status, version, last_sequence FROM engine_legs WHERE leg_id = %s",
        (leg_id,),
    ).fetchone()
    assert row == ("SENDING", 1, 1)


def test_deferred_trigger_rejects_mismatched_event(db) -> None:
    psycopg = _psycopg()
    _user_id, _request_id, leg_id = _seed(db)
    _advance_leg(db, leg_id, status="SENDING", version=1, sequence=1)
    _insert_event(db, leg_id, status="OPEN", version=1)
    with pytest.raises(psycopg.Error, match="must match the engine_events"):
        db.commit()
    db.rollback()
    _advance_leg(db, leg_id, status="SENDING", version=1, sequence=1)
    _insert_event(db, leg_id, status="SENDING", version=9)
    with pytest.raises(psycopg.Error, match="must match the engine_events"):
        db.commit()
    db.rollback()


def test_rls_is_enabled_on_all_three_tables(db) -> None:
    rows = db.execute(
        """
        SELECT relname, relrowsecurity
        FROM pg_class
        WHERE relnamespace = current_schema()::regnamespace
          AND relname IN ('engine_actions', 'engine_legs', 'engine_events')
        ORDER BY relname
        """
    ).fetchall()
    assert rows == [
        ("engine_actions", True),
        ("engine_events", True),
        ("engine_legs", True),
    ]


def test_migration_applied_twice_fails(db) -> None:
    psycopg = _psycopg()
    with pytest.raises(psycopg.Error):
        db.execute(_migration_sql())
        db.commit()
    db.rollback()
