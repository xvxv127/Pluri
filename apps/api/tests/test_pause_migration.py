"""Pause migration apply checks. Skip without the CI throwaway database."""

from tests.engine.postgres_db import drop_database, psycopg_module, skip_without_test_database
from tests.pause_db import create_all_migrations_database, create_pause_database


def test_pause_migration_applies_alone() -> None:
    skip_without_test_database()
    database, url = create_pause_database()
    psycopg = psycopg_module()
    try:
        conn = psycopg.connect(url)
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM information_schema.tables "
                "WHERE table_name IN ('pause_flags', 'pause_events')"
            ).fetchone()
            assert row is not None
            assert row[0] == 2
            seeded = conn.execute(
                "SELECT paused, reason_code FROM pause_flags WHERE scope = 'GLOBAL'"
            ).fetchone()
            assert seeded is not None
            assert seeded[0] is False
            assert seeded[1] == "INITIAL"
        finally:
            conn.close()
    finally:
        drop_database(database)


def test_all_migrations_apply_in_order() -> None:
    skip_without_test_database()
    database, url = create_all_migrations_database()
    psycopg = psycopg_module()
    try:
        conn = psycopg.connect(url)
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM information_schema.tables "
                "WHERE table_name IN "
                "('engine_actions', 'exchange_accounts', 'pause_flags')"
            ).fetchone()
            assert row is not None
            assert row[0] == 3
        finally:
            conn.close()
    finally:
        drop_database(database)
