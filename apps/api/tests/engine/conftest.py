"""Executor store fixture. Postgres skips without PLURI_TEST_DATABASE_URL."""

import pytest
from tests.engine.executor_support import (
    EngineStore,
    _pg_connect,
)
from tests.engine.postgres_db import (
    create_migrated_database,
    drop_database,
    skip_without_test_database,
)

from pluri_api.engine.memory_repository import InMemoryEngineRepository
from pluri_api.engine.postgres_repository import PostgresEngineRepository
from pluri_api.engine.repository import EngineRepository


@pytest.fixture(params=["memory", "postgres"])
def engine_store(request: pytest.FixtureRequest) -> EngineStore:
    if request.param == "memory":
        repo = InMemoryEngineRepository()

        def restart() -> EngineRepository:
            restored = InMemoryEngineRepository()
            restored.restore(repo.snapshot())
            return restored

        return EngineStore("memory", repo, restart)

    skip_without_test_database()
    database, url = create_migrated_database()
    request.addfinalizer(lambda: drop_database(database))

    def make() -> EngineRepository:
        return PostgresEngineRepository(_pg_connect(url))

    return EngineStore("postgres", make(), make)
