"""Credentials migration apply checks. Skip without the CI throwaway database."""

from tests.credentials_db import (
    create_all_migrations_database,
    create_credentials_database,
)
from tests.engine.postgres_db import drop_database, psycopg_module, skip_without_test_database


def test_credentials_migration_applies_alone() -> None:
    skip_without_test_database()
    database, url = create_credentials_database()
    psycopg = psycopg_module()
    try:
        conn = psycopg.connect(url)
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM information_schema.tables "
                "WHERE table_name IN "
                "('exchange_accounts', 'exchange_credentials', 'credential_audit')"
            ).fetchone()
            assert row is not None
            assert row[0] == 3
        finally:
            conn.close()
    finally:
        drop_database(database)


def test_all_four_migrations_apply_in_order() -> None:
    skip_without_test_database()
    database, url = create_all_migrations_database()
    psycopg = psycopg_module()
    try:
        conn = psycopg.connect(url)
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM information_schema.tables "
                "WHERE table_name IN "
                "('engine_actions', 'exchange_accounts', 'credential_audit')"
            ).fetchone()
            assert row is not None
            assert row[0] == 3
        finally:
            conn.close()
    finally:
        drop_database(database)