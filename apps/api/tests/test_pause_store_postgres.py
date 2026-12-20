"""Postgres pause store and SQL guards. Skip without the CI throwaway database."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from tests.engine.postgres_db import psycopg_module, skip_without_test_database
from tests.pause.store_contract import USER, run_pause_store_contract
from tests.pause_db import pause_database_url as pause_database_url

from pluri_api.pause_store import PostgresPauseStore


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


def _store(url: str) -> PostgresPauseStore:
    return PostgresPauseStore(_connect_factory(url))


async def test_postgres_pause_store_contract(pause_database_url: str) -> None:
    store = _store(pause_database_url)

    async def drop_global() -> None:
        psycopg = psycopg_module()
        conn = await psycopg.AsyncConnection.connect(
            pause_database_url, prepare_threshold=None
        )
        try:
            await conn.execute("ALTER TABLE pause_flags DISABLE TRIGGER pause_flags_no_delete")
            await conn.execute("DELETE FROM pause_flags WHERE scope = 'GLOBAL'")
            await conn.execute("ALTER TABLE pause_flags ENABLE TRIGGER pause_flags_no_delete")
            await conn.commit()
        finally:
            await conn.close()

    await run_pause_store_contract(store, drop_global)


def _must_fail(url: str, sql: str, params: tuple[object, ...] = ()) -> None:
    psycopg = psycopg_module()
    conn = psycopg.connect(url)
    try:
        with pytest.raises(Exception):
            conn.execute(sql, params)
            conn.commit()
        conn.rollback()
    finally:
        conn.close()


def test_postgres_pause_sql_guards(pause_database_url: str) -> None:
    skip_without_test_database()
    url = pause_database_url
    _must_fail(url, "DELETE FROM pause_flags")
    _must_fail(url, "TRUNCATE pause_flags")
    _must_fail(url, "DELETE FROM pause_events")
    _must_fail(url, "TRUNCATE pause_events")
    _must_fail(url, "UPDATE pause_events SET paused = true")
    _must_fail(
        url,
        "UPDATE pause_flags SET scope = 'USER', user_id = %s WHERE scope = 'GLOBAL'",
        (USER,),
    )
    _must_fail(
        url,
        """
        INSERT INTO pause_flags (
            scope, user_id, paused, reason_code, changed_ms, changed_by_kind, changed_by_id
        ) VALUES ('USER', %s, true, 'USER_PAUSE', 1, 'USER', %s)
        """,
        (USER, USER),
    )
    psycopg = psycopg_module()
    conn = psycopg.connect(url)
    try:
        conn.execute(
            """
            INSERT INTO pause_flags (
                scope, user_id, paused, reason_code, changed_ms, changed_by_kind, changed_by_id
            ) VALUES ('USER', %s, false, 'INITIAL', 1, 'SYSTEM', NULL)
            """,
            (USER,),
        )
        conn.execute(
            """
            INSERT INTO pause_events (
                occurred_ms, scope, user_id, paused, reason_code, actor_kind, actor_id
            ) VALUES (1, 'USER', %s, false, 'INITIAL', 'SYSTEM', NULL)
            """,
            (USER,),
        )
        conn.commit()
    finally:
        conn.close()
    _must_fail(
        url,
        "UPDATE pause_flags SET user_id = %s WHERE scope = 'USER' AND user_id = %s",
        ("user-9", USER),
    )
    _must_fail(
        url,
        """
        INSERT INTO pause_flags (
            scope, user_id, paused, reason_code, changed_ms, changed_by_kind, changed_by_id
        ) VALUES ('GLOBAL', NULL, true, 'SECOND', 1, 'SYSTEM', NULL)
        """,
    )
    _must_fail(
        url,
        """
        INSERT INTO pause_flags (
            scope, user_id, paused, reason_code, changed_ms, changed_by_kind, changed_by_id
        ) VALUES ('USER', %s, true, 'AGAIN', 1, 'USER', %s)
        """,
        (USER, USER),
    )
    _must_fail(
        url,
        "UPDATE pause_flags SET reason_code = %s WHERE scope = 'GLOBAL'",
        ("free text",),
    )

    conn = psycopg.connect(url)
    try:
        conn.execute(
            "UPDATE pause_flags SET paused = true, reason_code = 'HOLD' WHERE scope = 'GLOBAL'"
        )
        with pytest.raises(Exception):
            conn.commit()
        conn.rollback()
    finally:
        conn.close()

    conn = psycopg.connect(url)
    try:
        conn.execute(
            "UPDATE pause_flags SET paused = true, reason_code = 'HOLD' WHERE scope = 'GLOBAL'"
        )
        conn.execute(
            """
            INSERT INTO pause_events (
                occurred_ms, scope, user_id, paused, reason_code, actor_kind, actor_id
            ) VALUES (2, 'GLOBAL', NULL, false, 'HOLD', 'OPERATOR', 'op-1')
            """
        )
        with pytest.raises(Exception):
            conn.commit()
        conn.rollback()
    finally:
        conn.close()
