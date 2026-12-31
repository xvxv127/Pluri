"""Postgres outbox store tests. Skip without the CI throwaway database."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from tests.credentials.outbox_contract import NOW, SHARED_CHECKS, draft
from tests.credentials_outbox_db import outbox_database_url as outbox_database_url
from tests.engine.postgres_db import psycopg_module, skip_without_test_database

from pluri_api.credentials.postgres_outbox import PostgresOutboxStore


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


def _store(url: str) -> PostgresOutboxStore:
    return PostgresOutboxStore(_connect_factory(url))


@pytest.fixture
def store(outbox_database_url: str) -> PostgresOutboxStore:
    return _store(outbox_database_url)


@pytest.mark.parametrize("check", SHARED_CHECKS, ids=lambda item: item.__name__)
async def test_postgres_outbox_contract(store: PostgresOutboxStore, check) -> None:
    await check(store)


async def test_postgres_sent_row_is_unchanged(
    store: PostgresOutboxStore, outbox_database_url: str
) -> None:
    skip_without_test_database()
    await store.enqueue(draft(), NOW)
    item_id = (await store.list_due(NOW, 1))[0].id
    await store.mark_sent(item_id, NOW + 1)
    await store.record_failure(item_id, NOW + 40, 1)
    psycopg = psycopg_module()
    conn = await psycopg.AsyncConnection.connect(
        outbox_database_url, prepare_threshold=None
    )
    try:
        result = await conn.execute(
            "SELECT status, attempts, sent_ms, next_attempt_ms "
            "FROM security_outbox WHERE id = %s",
            (item_id,),
        )
        row = await result.fetchone()
        assert row is not None
        assert row[0] == "SENT"
        assert row[1] == 0
        assert row[2] == NOW + 1
        assert row[3] == NOW
    finally:
        await conn.close()
