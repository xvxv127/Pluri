"""Shared throwaway Postgres helpers for engine schema and repository tests."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import urlparse, urlunparse
from uuid import uuid4

import pytest

TEST_DATABASE_URL = os.environ.get("PLURI_TEST_DATABASE_URL")
_MIGRATION_HEADER = "-- Engine storage schema."
_SKIP_REASON = (
    "PLURI_TEST_DATABASE_URL is not set; these tests need the CI throwaway Postgres"
)


def migrations_dir() -> Path:
    """Find supabase/migrations by walking up from this helper file."""
    start = Path(__file__).resolve()
    tried: list[str] = []
    for folder in (start.parent, *start.parents):
        candidate = folder / "supabase" / "migrations"
        tried.append(str(candidate))
        if candidate.is_dir():
            return candidate
    raise AssertionError(
        "supabase/migrations was not found. Tried: " + "; ".join(tried)
    )


def engine_schema_files() -> list[Path]:
    files = sorted(
        [
            *migrations_dir().glob("*_engine_schema.sql"),
            *migrations_dir().glob("*_engine_leg_orders.sql"),
            *migrations_dir().glob("*_engine_done_status.sql"),
        ]
    )
    assert len(files) == 3, "exactly three engine schema migrations are required"
    assert files[0].name.endswith("_engine_schema.sql"), (
        "the engine_schema migration must come first"
    )
    assert files[1].name.endswith("_engine_leg_orders.sql"), (
        "the engine_leg_orders migration must come second"
    )
    return files


def migration_sql() -> str:
    files = engine_schema_files()
    # Read as UTF-8 text. Path handles Windows and Linux separators.
    # Newlines are left as stored; Postgres accepts LF and CRLF.
    return "\n".join(path.read_text(encoding="utf-8") for path in files)


def psycopg_module():
    return pytest.importorskip("psycopg")


def sql_module():
    psycopg_module()
    from psycopg import sql

    return sql


def url_for_database(url: str, database: str) -> str:
    parsed = urlparse(url)
    return urlunparse(parsed._replace(path="/" + database))


def skip_without_test_database() -> None:
    if not TEST_DATABASE_URL:
        pytest.skip(_SKIP_REASON)


def create_migrated_database() -> tuple[str, str]:
    """Create a fresh database, apply the engine migrations, return name and URL."""
    skip_without_test_database()
    assert TEST_DATABASE_URL is not None
    psycopg = psycopg_module()
    sql = sql_module()
    database = "engine_test_" + uuid4().hex
    admin = psycopg.connect(TEST_DATABASE_URL, autocommit=True)
    try:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
    finally:
        admin.close()
    url = url_for_database(TEST_DATABASE_URL, database)
    conn = psycopg.connect(url)
    try:
        # No parameters: psycopg then sends the file as-is, including '%' and '?'.
        for path in engine_schema_files():
            conn.execute(path.read_text(encoding="utf-8"))
        conn.commit()
    finally:
        conn.close()
    return database, url


def drop_database(database: str) -> None:
    if not TEST_DATABASE_URL:
        return
    psycopg = psycopg_module()
    sql = sql_module()
    admin = psycopg.connect(TEST_DATABASE_URL, autocommit=True)
    try:
        admin.execute(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                sql.Identifier(database)
            )
        )
    finally:
        admin.close()


@pytest.fixture
def migrated_database_url() -> Iterator[str]:
    skip_without_test_database()
    database, url = create_migrated_database()
    try:
        yield url
    finally:
        drop_database(database)


@pytest.fixture
def db(migrated_database_url: str) -> Iterator[object]:
    psycopg = psycopg_module()
    conn = psycopg.connect(migrated_database_url)
    try:
        yield conn
    finally:
        conn.close()


def migration_header() -> str:
    return _MIGRATION_HEADER
