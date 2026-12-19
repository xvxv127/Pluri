"""Schema tests against the CI throwaway Postgres. Raw SQL only. No repository."""

from __future__ import annotations

import json
from uuid import uuid4

import pytest
from tests.engine.postgres_db import TEST_DATABASE_URL as _URL
from tests.engine.postgres_db import db as db
from tests.engine.postgres_db import engine_schema_files as _engine_schema_files
from tests.engine.postgres_db import migrated_database_url as migrated_database_url
from tests.engine.postgres_db import migration_header as _migration_header
from tests.engine.postgres_db import migration_sql as _migration_sql
from tests.engine.postgres_db import psycopg_module as _psycopg
from tests.engine.postgres_db import sql_module as _sql
from tests.engine.postgres_db import url_for_database as _url_for_database


def test_migration_locator_finds_both_engine_schema_files() -> None:
    files = _engine_schema_files()
    assert len(files) == 3, "exactly three engine schema migrations are required"
    assert files[0].name.endswith("_engine_schema.sql")
    assert files[1].name.endswith("_engine_leg_orders.sql")
    assert files[2].name.endswith("_engine_done_status.sql")
    text = files[0].read_text(encoding="utf-8")
    assert text.strip() != ""
    assert text.startswith(_migration_header())
    second = files[1].read_text(encoding="utf-8")
    assert second.strip() != ""
    third = files[2].read_text(encoding="utf-8")
    assert third.strip() != ""


def _ids() -> tuple[str, str, str]:
    return "user-1", str(uuid4()), str(uuid4())


def _leg_payload(
    user_request: tuple[str, str],
    leg_id: str,
    *,
    status: str = "PENDING",
    version: int = 0,
    last_sequence: int = 0,
    attempts: list[dict[str, str]] | None = None,
    account_ref: str = "acct-1",
    exchange_code: str = "hyperliquid",
) -> str:
    _user_id, request_id = user_request
    payload = {
        "request_id": request_id,
        "leg_id": leg_id,
        "account_ref": account_ref,
        "exchange_code": exchange_code,
        "quantity": "1",
        "status": status,
        "filled_quantity": "0",
        "attempts": attempts or [],
        "version": version,
        "last_sequence": last_sequence,
    }
    return json.dumps(payload)


def _insert_action(conn, user_id: str, request_id: str) -> None:
    conn.execute(
        """
        INSERT INTO engine_actions (
            user_id, request_id, kind, request_fingerprint, created_ms
        ) VALUES (%s, %s, 'OPEN', 'fp-1', 1000)
        """,
        (user_id, request_id),
    )


def _insert_leg(
    conn,
    user_id: str,
    request_id: str,
    leg_id: str,
    *,
    status: str = "PENDING",
    version: int = 0,
    last_sequence: int = 0,
    last_attempt_state: str | None = None,
    position: int = 0,
    leg: str | None = None,
    initial_leg: str | None = None,
    with_spec: bool = True,
) -> None:
    payload = leg or _leg_payload(
        (user_id, request_id),
        leg_id,
        status=status,
        version=version,
        last_sequence=last_sequence,
        attempts=[{"state": last_attempt_state}] if last_attempt_state else [],
    )
    conn.execute(
        """
        INSERT INTO engine_legs (
            leg_id, user_id, request_id, account_ref, exchange_code,
            status, version, last_sequence, last_attempt_state, position, leg, initial_leg
        ) VALUES (
            %s, %s, %s, 'acct-1', 'hyperliquid',
            %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb
        )
        """,
        (
            leg_id,
            user_id,
            request_id,
            status,
            version,
            last_sequence,
            last_attempt_state,
            position,
            payload,
            initial_leg or payload,
        ),
    )
    if with_spec:
        _insert_spec(conn, leg_id)


def _insert_spec(conn, leg_id: str, spec: str | None = None) -> None:
    conn.execute(
        """
        INSERT INTO engine_leg_orders (leg_id, spec, created_ms)
        VALUES (%s, %s::jsonb, 1000)
        """,
        (leg_id, spec or '{"order_type":"LIMIT","quantity":"1"}'),
    )


def _seed(conn) -> tuple[str, str, str]:
    user_id, request_id, leg_id = _ids()
    _insert_action(conn, user_id, request_id)
    _insert_leg(conn, user_id, request_id, leg_id)
    conn.commit()
    return user_id, request_id, leg_id


def _advance_leg(
    conn,
    user_id: str,
    request_id: str,
    leg_id: str,
    *,
    status: str = "SENDING",
    version: int = 1,
    sequence: int = 1,
    attempt_state: str | None = "SENDING",
) -> None:
    payload = _leg_payload(
        (user_id, request_id),
        leg_id,
        status=status,
        version=version,
        last_sequence=sequence,
        attempts=[{"state": attempt_state}] if attempt_state else [],
    )
    conn.execute(
        """
        UPDATE engine_legs
        SET status = %s,
            version = %s,
            last_sequence = %s,
            last_attempt_state = %s,
            leg = %s::jsonb
        WHERE leg_id = %s
        """,
        (status, version, sequence, attempt_state, payload, leg_id),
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
        WHERE schemaname = 'public'
        ORDER BY tablename
        """
    ).fetchall()
    assert [row[0] for row in rows] == [
        "engine_actions",
        "engine_events",
        "engine_leg_orders",
        "engine_legs",
    ]
    constraints = {
        row[0]
        for row in db.execute(
            """
            SELECT conname
            FROM pg_constraint
            WHERE connamespace = 'public'::regnamespace
            """
        ).fetchall()
    }
    assert "engine_actions_pkey" in constraints
    assert "engine_legs_pkey" in constraints
    assert "engine_events_pkey" in constraints
    assert "engine_legs_action_fk" in constraints
    assert "engine_events_leg_fk" in constraints
    assert "engine_leg_orders_pkey" in constraints
    indexes = {
        row[0]
        for row in db.execute(
            """
            SELECT indexname
            FROM pg_indexes
            WHERE schemaname = 'public'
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
    user_id, request_id, leg_id = _seed(db)
    _advance_leg(db, user_id, request_id, leg_id)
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
    bad_status_id = str(uuid4())
    with pytest.raises(psycopg.Error):
        _insert_leg(
            db,
            user_id,
            request_id,
            bad_status_id,
            status="NOT_A_STATUS",
        )
        db.commit()
    db.rollback()
    bad_attempt_id = str(uuid4())
    with pytest.raises(psycopg.Error):
        _insert_leg(
            db,
            user_id,
            request_id,
            bad_attempt_id,
            last_attempt_state="LIVE",
        )
        db.commit()
    db.rollback()


def test_events_update_delete_and_truncate_are_rejected(db) -> None:
    psycopg = _psycopg()
    user_id, request_id, leg_id = _seed(db)
    _advance_leg(db, user_id, request_id, leg_id)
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
    user_id, request_id, leg_id = _seed(db)
    with pytest.raises(psycopg.Error, match="exactly 1"):
        _advance_leg(db, user_id, request_id, leg_id, sequence=2, version=1)
        db.commit()
    db.rollback()
    with pytest.raises(psycopg.Error, match="exactly 1"):
        _advance_leg(db, user_id, request_id, leg_id, sequence=1, version=2)
        db.commit()
    db.rollback()
    with pytest.raises(psycopg.Error, match="exactly 1"):
        db.execute(
            "UPDATE engine_legs SET leg = leg WHERE leg_id = %s",
            (leg_id,),
        )
        db.commit()
    db.rollback()


def test_legs_immutable_columns_cannot_change(db) -> None:
    psycopg = _psycopg()
    user_id, request_id, leg_id = _seed(db)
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
    user_id, request_id, leg_id = _seed(db)
    _advance_leg(db, user_id, request_id, leg_id)
    with pytest.raises(psycopg.Error, match="must match the engine_events"):
        db.commit()
    db.rollback()


def test_deferred_trigger_accepts_matching_event_in_same_transaction(db) -> None:
    user_id, request_id, leg_id = _seed(db)
    _advance_leg(db, user_id, request_id, leg_id)
    _insert_event(db, leg_id)
    db.commit()
    row = db.execute(
        "SELECT status, version, last_sequence FROM engine_legs WHERE leg_id = %s",
        (leg_id,),
    ).fetchone()
    assert row == ("SENDING", 1, 1)


def test_deferred_trigger_rejects_mismatched_event(db) -> None:
    psycopg = _psycopg()
    user_id, request_id, leg_id = _seed(db)
    _advance_leg(db, user_id, request_id, leg_id, status="SENDING", version=1, sequence=1)
    _insert_event(db, leg_id, status="OPEN", version=1)
    with pytest.raises(psycopg.Error, match="must match the engine_events"):
        db.commit()
    db.rollback()
    _advance_leg(db, user_id, request_id, leg_id, status="SENDING", version=1, sequence=1)
    _insert_event(db, leg_id, status="SENDING", version=9)
    with pytest.raises(psycopg.Error, match="must match the engine_events"):
        db.commit()
    db.rollback()


def test_rls_is_enabled_on_all_three_tables(db) -> None:
    rows = db.execute(
        """
        SELECT relname, relrowsecurity
        FROM pg_class
        WHERE relnamespace = 'public'::regnamespace
          AND relname IN ('engine_actions', 'engine_legs', 'engine_events')
        ORDER BY relname
        """
    ).fetchall()
    assert rows == [
        ("engine_actions", True),
        ("engine_events", True),
        ("engine_legs", True),
    ]


def test_rls_blocks_ordinary_role_reads_and_inserts(db) -> None:
    psycopg = _psycopg()
    sql = _sql()
    user_id, request_id, _leg_id = _seed(db)
    role = "engine_rls_" + uuid4().hex
    password = uuid4().hex
    other = None
    try:
        db.execute(
            sql.SQL(
                "CREATE ROLE {} NOSUPERUSER NOBYPASSRLS NOINHERIT LOGIN PASSWORD {}"
            ).format(sql.Identifier(role), sql.Literal(password))
        )
        db.execute(
            sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                sql.Identifier(db.info.dbname),
                sql.Identifier(role),
            )
        )
        db.execute(
            sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
                sql.Identifier("public"),
                sql.Identifier(role),
            )
        )
        db.execute(
            sql.SQL(
                "GRANT SELECT, INSERT, UPDATE ON engine_actions, engine_legs, engine_events TO {}"
            ).format(sql.Identifier(role))
        )
        db.commit()
        other = psycopg.connect(
            _url_for_database(_URL, db.info.dbname),
            user=role,
            password=password,
        )
        assert other.execute("SELECT count(*) FROM engine_actions").fetchone()[0] == 0
        assert other.execute("SELECT count(*) FROM engine_legs").fetchone()[0] == 0
        assert other.execute("SELECT count(*) FROM engine_events").fetchone()[0] == 0
        with pytest.raises(psycopg.Error):
            other.execute(
                """
                INSERT INTO engine_actions (
                    user_id, request_id, kind, request_fingerprint, created_ms
                ) VALUES ('user-2', %s, 'OPEN', 'fp-2', 1000)
                """,
                (str(uuid4()),),
            )
            other.commit()
        other.rollback()
        owner_count = db.execute("SELECT count(*) FROM engine_actions").fetchone()[0]
        assert owner_count == 1
        assert user_id == "user-1"
        assert request_id
    finally:
        if other is not None:
            other.close()
        db.rollback()
        try:
            db.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
        except psycopg.Error:
            db.rollback()
        db.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))
        db.commit()


def test_migration_applied_twice_fails(db) -> None:
    psycopg = _psycopg()
    with pytest.raises(psycopg.Error):
        db.execute(_migration_sql())
        db.commit()
    db.rollback()


def test_both_migrations_applied_in_order(db) -> None:
    files = _engine_schema_files()
    assert files[0].name < files[1].name < files[2].name
    row = db.execute(
        """
        SELECT count(*)
        FROM pg_tables
        WHERE schemaname = 'public' AND tablename = 'engine_leg_orders'
        """
    ).fetchone()
    assert row == (1,)
    trigger = db.execute(
        """
        SELECT tgname
        FROM pg_trigger
        WHERE tgname = 'engine_legs_require_spec'
        """
    ).fetchone()
    assert trigger == ("engine_legs_require_spec",)


def test_leg_orders_update_delete_and_truncate_are_rejected(db) -> None:
    psycopg = _psycopg()
    _user_id, _request_id, leg_id = _seed(db)
    with pytest.raises(psycopg.Error, match="immutable"):
        db.execute(
            "UPDATE engine_leg_orders SET created_ms = 2 WHERE leg_id = %s",
            (leg_id,),
        )
        db.commit()
    db.rollback()
    with pytest.raises(psycopg.Error, match="immutable"):
        db.execute("DELETE FROM engine_leg_orders WHERE leg_id = %s", (leg_id,))
        db.commit()
    db.rollback()
    with pytest.raises(psycopg.Error, match="immutable"):
        db.execute("TRUNCATE engine_leg_orders")
        db.commit()
    db.rollback()


def test_leg_orders_foreign_key_is_enforced(db) -> None:
    psycopg = _psycopg()
    with pytest.raises(psycopg.Error):
        _insert_spec(db, str(uuid4()))
        db.commit()
    db.rollback()


def test_leg_orders_spec_with_client_order_id_is_rejected(db) -> None:
    psycopg = _psycopg()
    user_id, request_id, leg_id = _ids()
    _insert_action(db, user_id, request_id)
    _insert_leg(db, user_id, request_id, leg_id, with_spec=False)
    with pytest.raises(psycopg.Error):
        _insert_spec(db, leg_id, '{"client_order_id":"abc","quantity":"1"}')
        db.commit()
    db.rollback()


def test_leg_orders_non_object_spec_is_rejected(db) -> None:
    psycopg = _psycopg()
    user_id, request_id, leg_id = _ids()
    _insert_action(db, user_id, request_id)
    _insert_leg(db, user_id, request_id, leg_id, with_spec=False)
    with pytest.raises(psycopg.Error):
        _insert_spec(db, leg_id, '["not-an-object"]')
        db.commit()
    db.rollback()


def test_deferred_trigger_rejects_leg_without_spec(db) -> None:
    psycopg = _psycopg()
    user_id, request_id, leg_id = _ids()
    _insert_action(db, user_id, request_id)
    _insert_leg(db, user_id, request_id, leg_id, with_spec=False)
    with pytest.raises(psycopg.Error, match="engine_leg_orders"):
        db.commit()
    db.rollback()


def test_deferred_trigger_accepts_spec_in_same_transaction(db) -> None:
    user_id, request_id, leg_id = _ids()
    _insert_action(db, user_id, request_id)
    _insert_leg(db, user_id, request_id, leg_id, with_spec=False)
    _insert_spec(db, leg_id)
    db.commit()
    row = db.execute(
        "SELECT count(*) FROM engine_leg_orders WHERE leg_id = %s",
        (leg_id,),
    ).fetchone()
    assert row == (1,)


def test_rls_is_enabled_on_engine_leg_orders(db) -> None:
    row = db.execute(
        """
        SELECT relrowsecurity
        FROM pg_class
        WHERE relnamespace = 'public'::regnamespace
          AND relname = 'engine_leg_orders'
        """
    ).fetchone()
    assert row == (True,)


def test_rls_blocks_ordinary_role_on_engine_leg_orders(db) -> None:
    psycopg = _psycopg()
    sql = _sql()
    _user_id, _request_id, leg_id = _seed(db)
    role = "engine_rls_" + uuid4().hex
    password = uuid4().hex
    other = None
    try:
        db.execute(
            sql.SQL(
                "CREATE ROLE {} NOSUPERUSER NOBYPASSRLS NOINHERIT LOGIN PASSWORD {}"
            ).format(sql.Identifier(role), sql.Literal(password))
        )
        db.execute(
            sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                sql.Identifier(db.info.dbname),
                sql.Identifier(role),
            )
        )
        db.execute(
            sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
                sql.Identifier("public"),
                sql.Identifier(role),
            )
        )
        db.execute(
            sql.SQL("GRANT SELECT, INSERT, UPDATE ON engine_leg_orders TO {}").format(
                sql.Identifier(role)
            )
        )
        db.commit()
        other = psycopg.connect(
            _url_for_database(_URL, db.info.dbname),
            user=role,
            password=password,
        )
        assert other.execute("SELECT count(*) FROM engine_leg_orders").fetchone()[0] == 0
        with pytest.raises(psycopg.Error):
            other.execute(
                """
                INSERT INTO engine_leg_orders (leg_id, spec, created_ms)
                VALUES (%s, '{"quantity":"1"}'::jsonb, 1000)
                """,
                (leg_id,),
            )
            other.commit()
        other.rollback()
        owner_count = db.execute("SELECT count(*) FROM engine_leg_orders").fetchone()[0]
        assert owner_count == 1
    finally:
        if other is not None:
            other.close()
        db.rollback()
        try:
            db.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
        except psycopg.Error:
            db.rollback()
        db.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))
        db.commit()


def test_event_gap_insert_is_rejected(db) -> None:
    psycopg = _psycopg()
    user_id, request_id, leg_id = _seed(db)
    _advance_leg(db, user_id, request_id, leg_id)
    _insert_event(db, leg_id)
    db.commit()
    with pytest.raises(psycopg.Error, match="no gaps"):
        _insert_event(db, leg_id, sequence=3, version=2)
        db.commit()
    db.rollback()


def test_first_event_must_be_sequence_one(db) -> None:
    psycopg = _psycopg()
    _user_id, _request_id, leg_id = _seed(db)
    with pytest.raises(psycopg.Error, match="no gaps"):
        _insert_event(db, leg_id, sequence=2)
        db.commit()
    db.rollback()


def test_event_skipping_ahead_is_rejected(db) -> None:
    psycopg = _psycopg()
    user_id, request_id, leg_id = _seed(db)
    _advance_leg(db, user_id, request_id, leg_id)
    _insert_event(db, leg_id, sequence=1)
    db.commit()
    _advance_leg(
        db,
        user_id,
        request_id,
        leg_id,
        version=2,
        sequence=2,
        status="OPEN",
        attempt_state="PLACED",
    )
    with pytest.raises(psycopg.Error, match="no gaps"):
        _insert_event(db, leg_id, sequence=3, status="OPEN", version=2)
        db.commit()
    db.rollback()


def test_orphan_event_beyond_leg_is_rejected_at_commit(db) -> None:
    psycopg = _psycopg()
    _user_id, _request_id, leg_id = _seed(db)
    _insert_event(db, leg_id, sequence=1)
    with pytest.raises(psycopg.Error, match="beyond the committed leg"):
        db.commit()
    db.rollback()


def test_leg_update_and_event_in_one_transaction_are_accepted(db) -> None:
    user_id, request_id, leg_id = _seed(db)
    _advance_leg(db, user_id, request_id, leg_id)
    _insert_event(db, leg_id)
    db.commit()
    row = db.execute(
        "SELECT last_sequence FROM engine_legs WHERE leg_id = %s",
        (leg_id,),
    ).fetchone()
    assert row == (1,)


@pytest.mark.parametrize(
    "column,value",
    [
        ("status", "OPEN"),
        ("version", 4),
        ("last_sequence", 3),
        ("leg_id", "changed"),
        ("request_id", "changed"),
        ("account_ref", "acct-9"),
        ("exchange_code", "other"),
    ],
)
def test_leg_json_must_match_columns(db, column: str, value: object) -> None:
    psycopg = _psycopg()
    user_id, request_id, leg_id = _ids()
    _insert_action(db, user_id, request_id)
    db.commit()
    payload = json.loads(_leg_payload((user_id, request_id), leg_id))
    payload[column] = value
    with pytest.raises(psycopg.Error):
        _insert_leg(
            db,
            user_id,
            request_id,
            leg_id,
            leg=json.dumps(payload),
            initial_leg=json.dumps(payload),
        )
        db.commit()
    db.rollback()


def test_leg_json_missing_key_is_rejected(db) -> None:
    psycopg = _psycopg()
    user_id, request_id, leg_id = _ids()
    _insert_action(db, user_id, request_id)
    db.commit()
    payload = json.loads(_leg_payload((user_id, request_id), leg_id))
    del payload["status"]
    with pytest.raises(psycopg.Error):
        _insert_leg(
            db,
            user_id,
            request_id,
            leg_id,
            leg=json.dumps(payload),
            initial_leg=json.dumps(payload),
        )
        db.commit()
    db.rollback()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"status": "SENDING"},
        {"version": 1},
        {"last_sequence": 1},
        {"last_attempt_state": "SENDING"},
        {"mismatch_initial": True},
    ],
)
def test_non_fresh_leg_insert_is_rejected(db, kwargs: dict[str, object]) -> None:
    psycopg = _psycopg()
    user_id, request_id, leg_id = _ids()
    _insert_action(db, user_id, request_id)
    db.commit()
    insert_kwargs = dict(kwargs)
    mismatch = bool(insert_kwargs.pop("mismatch_initial", False))
    payload = _leg_payload(
        (user_id, request_id),
        leg_id,
        status=str(insert_kwargs.get("status", "PENDING")),
        version=int(insert_kwargs.get("version", 0)),
        last_sequence=int(insert_kwargs.get("last_sequence", 0)),
        attempts=(
            [{"state": str(insert_kwargs["last_attempt_state"])}]
            if insert_kwargs.get("last_attempt_state")
            else []
        ),
    )
    initial = payload
    if mismatch:
        initial_payload = json.loads(payload)
        initial_payload["quantity"] = "2"
        initial = json.dumps(initial_payload)
    with pytest.raises(psycopg.Error, match="fresh PENDING"):
        _insert_leg(
            db,
            user_id,
            request_id,
            leg_id,
            status=str(insert_kwargs.get("status", "PENDING")),
            version=int(insert_kwargs.get("version", 0)),
            last_sequence=int(insert_kwargs.get("last_sequence", 0)),
            last_attempt_state=(
                str(insert_kwargs["last_attempt_state"])
                if insert_kwargs.get("last_attempt_state")
                else None
            ),
            leg=payload,
            initial_leg=initial,
        )
        db.commit()
    db.rollback()


def test_duplicate_leg_position_is_rejected(db) -> None:
    psycopg = _psycopg()
    user_id, request_id, _leg_id = _seed(db)
    with pytest.raises(psycopg.Error):
        _insert_leg(db, user_id, request_id, str(uuid4()), position=0)
        db.commit()
    db.rollback()


def test_negative_leg_position_is_rejected(db) -> None:
    psycopg = _psycopg()
    user_id, request_id, _leg_id = _ids()
    _insert_action(db, user_id, request_id)
    db.commit()
    with pytest.raises(psycopg.Error):
        _insert_leg(db, user_id, request_id, str(uuid4()), position=-1)
        db.commit()
    db.rollback()


def test_done_status_is_allowed_after_operation_done(db) -> None:
    user_id, request_id, leg_id = _seed(db)
    _advance_leg(db, user_id, request_id, leg_id, status="SENDING", version=1, sequence=1)
    _insert_event(db, leg_id, status="SENDING", version=1)
    db.commit()
    _advance_leg(
        db,
        user_id,
        request_id,
        leg_id,
        status="DONE",
        version=2,
        sequence=2,
        attempt_state="PLACED",
    )
    db.execute(
        """
        INSERT INTO engine_events (
            leg_id, sequence, event_type, payload, recorded_ms,
            resulting_status, resulting_version
        ) VALUES (%s, 2, 'OperationDone', '{}'::jsonb, 1000, 'DONE', 2)
        """,
        (leg_id,),
    )
    db.commit()
    row = db.execute(
        "SELECT status, version, last_sequence FROM engine_legs WHERE leg_id = %s",
        (leg_id,),
    ).fetchone()
    assert row == ("DONE", 2, 2)


def test_done_status_with_a_mismatched_event_is_refused(db) -> None:
    psycopg = _psycopg()
    user_id, request_id, leg_id = _seed(db)
    _advance_leg(db, user_id, request_id, leg_id, status="SENDING", version=1, sequence=1)
    _insert_event(db, leg_id, status="SENDING", version=1)
    db.commit()
    _advance_leg(
        db,
        user_id,
        request_id,
        leg_id,
        status="DONE",
        version=2,
        sequence=2,
        attempt_state="PLACED",
    )
    _insert_event(db, leg_id, sequence=2, status="SENDING", version=2)
    with pytest.raises(psycopg.Error, match="must match the engine_events"):
        db.commit()
    db.rollback()


def test_done_status_migration_can_be_applied_twice(db) -> None:
    third = _engine_schema_files()[2]
    db.execute(third.read_text(encoding="utf-8"))
    db.commit()
    row = db.execute(
        """
        SELECT pg_get_constraintdef(oid)
        FROM pg_constraint
        WHERE conname = 'engine_legs_status_allowed'
        """
    ).fetchone()
    assert row is not None
    assert "DONE" in row[0]


def test_leg_position_cannot_be_updated(db) -> None:
    psycopg = _psycopg()
    _user_id, _request_id, leg_id = _seed(db)
    with pytest.raises(psycopg.Error, match="immutable"):
        db.execute(
            """
            UPDATE engine_legs
            SET position = 1, version = 1, last_sequence = 1
            WHERE leg_id = %s
            """,
            (leg_id,),
        )
        db.commit()
    db.rollback()
