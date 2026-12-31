"""Throwaway Postgres helpers for security outbox tests."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest
from tests.credentials_db import credentials_schema_file
from tests.engine.postgres_db import (
    TEST_DATABASE_URL,
    drop_database,
    engine_schema_files,
    migrations_dir,
    psycopg_module,
    skip_without_test_database,
    sql_module,
    url_for_database,
)
from tests.pause_db import pause_schema_file, watch_schema_file


def outbox_schema_file() -> Path:
    files = sorted(migrations_dir().glob("*_security_outbox.sql"))
    assert len(files) == 1, "exactly one security outbox migration is required"
    return files[0]


def all_migration_files() -> list[Path]:
    files = [
        *engine_schema_files(),
        credentials_schema_file(),
        pause_schema_file(),
        watch_schema_file(),
        outbox_schema_file(),
    ]
    expected = sorted(migrations_dir().glob("*.sql"))
    assert [path.name for path in files] == [path.name for path in expected]
    assert files[-1].name.endswith("_security_outbox.sql")
    return files


def _apply(url: str, paths: list[Path]) -> None:
    psycopg = psycopg_module()
    conn = psycopg.connect(url)
    try:
        for path in paths:
            conn.execute(path.read_text(encoding="utf-8"))
        conn.commit()
    finally:
        conn.close()


def create_empty_database() -> tuple[str, str]:
    skip_without_test_database()
    assert TEST_DATABASE_URL is not None
    psycopg = psycopg_module()
    sql = sql_module()
    database = "outbox_test_" + uuid4().hex
    admin = psycopg.connect(TEST_DATABASE_URL, autocommit=True)
    try:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
    finally:
        admin.close()
    return database, url_for_database(TEST_DATABASE_URL, database)


def create_all_migrations_database() -> tuple[str, str]:
    database, url = create_empty_database()
    _apply(url, all_migration_files())
    return database, url


@pytest.fixture
def outbox_database_url() -> Iterator[str]:
    skip_without_test_database()
    database, url = create_all_migrations_database()
    try:
        yield url
    finally:
        drop_database(database)
