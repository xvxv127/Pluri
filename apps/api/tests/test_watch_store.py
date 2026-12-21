"""Watcher cursor codec and store. Postgres skips without the CI throwaway database."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path

import pytest
from tests.engine.postgres_db import drop_database, psycopg_module, skip_without_test_database
from tests.watch_db import create_all_migrations_database, create_watch_database
from tests.watch_db import watch_database_url as watch_database_url

from pluri_api.domain.errors import ValidationFailed
from pluri_api.exchanges.hyperliquid.state_events import StakingSnapshot
from pluri_api.watch.agent_watch import AgentCursor
from pluri_api.watch.cursor import LedgerCursor
from pluri_api.watch.cursor_codec import decode, encode
from pluri_api.watch.models import PollStatus, Severity, WatchAccount, WatchEvent, WatchKind
from pluri_api.watch.postgres_store import PostgresWatchStore
from pluri_api.watch.sinks import StoreAlertSink
from pluri_api.watch.staking_watch import StakingCursor
from pluri_api.watch.store import CursorConflict, MemoryWatchStore, WatchStore
from pluri_api.watch.vault_watch import VaultCursor
from pluri_api.watch.watcher import LedgerWatcher

_ACCOUNT = WatchAccount(
    account_ref="acct-store",
    exchange_code="hyperliquid",
    address="0x1111111111111111111111111111111111111111",
)
_KEY_A = "a" * 64
_KEY_B = "b" * 64
_KEY_C = "c" * 64
_SOURCE_FILES = (
    Path(__file__).resolve().parents[1] / "src" / "pluri_api" / "watch" / "cursor_codec.py",
    Path(__file__).resolve().parents[1] / "src" / "pluri_api" / "watch" / "store.py",
    Path(__file__).resolve().parents[1] / "src" / "pluri_api" / "watch" / "postgres_store.py",
    Path(__file__).resolve().parents[1] / "src" / "pluri_api" / "watch" / "sinks.py",
)


def _clock() -> int:
    return 5_000


def _event(
    key: str,
    *,
    account_ref: str = "acct-store",
    kind: WatchKind = WatchKind.DEPOSIT,
    time_ms: int = 10,
) -> WatchEvent:
    return WatchEvent(
        account_ref=account_ref,
        kind=kind,
        severity=Severity.LOW,
        time_ms=time_ms,
        event_key=key,
    )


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


def test_codec_round_trips_non_trivial_cursors() -> None:
    ledger = LedgerCursor(
        since_ms=20,
        boundary_keys={"k1", "k2"},
        unplaced_seen={"u1": None, "u2": None},
        consecutive_failures=2,
        blind_reported=True,
    )
    decoded_ledger = decode("LEDGER", encode(ledger))
    assert isinstance(decoded_ledger, LedgerCursor)
    assert decoded_ledger.since_ms == 20
    assert decoded_ledger.boundary_keys == {"k1", "k2"}
    assert list(decoded_ledger.unplaced_seen) == ["u1", "u2"]
    assert decoded_ledger.consecutive_failures == 2
    assert decoded_ledger.blind_reported is True

    agents = AgentCursor(
        reported_keys={"r1": None, "r2": None},
        missing_key="m1",
        consecutive_failures=1,
        blind_reported=True,
    )
    decoded_agents = decode("AGENTS", encode(agents))
    assert isinstance(decoded_agents, AgentCursor)
    assert list(decoded_agents.reported_keys) == ["r1", "r2"]
    assert decoded_agents.missing_key == "m1"

    staking = StakingCursor(
        last=StakingSnapshot(
            delegated=Decimal("1.5"),
            undelegated=Decimal("0.0"),
            total_pending_withdrawal=Decimal("2.0"),
            n_pending_withdrawals=3,
        ),
        consecutive_failures=4,
        blind_reported=False,
    )
    decoded_staking = decode("STAKING", encode(staking))
    assert isinstance(decoded_staking, StakingCursor)
    assert decoded_staking.last is not None
    assert decoded_staking.last.delegated == Decimal("1.5")
    assert decoded_staking.last.n_pending_withdrawals == 3

    vaults = VaultCursor(
        known={"v1": None, "v2": None},
        baselined=True,
        consecutive_failures=1,
        blind_reported=False,
    )
    decoded_vaults = decode("VAULTS", encode(vaults))
    assert isinstance(decoded_vaults, VaultCursor)
    assert list(decoded_vaults.known) == ["v1", "v2"]
    assert decoded_vaults.baselined is True


@pytest.mark.parametrize(
    "payload",
    [{}, {"v": 2}, {"v": 1}, "nope", {"v": 1, "since_ms": "x"}],
)
def test_codec_rejects_malformed_and_wrong_version(payload: object) -> None:
    with pytest.raises(ValidationFailed):
        decode("LEDGER", payload)


def test_empty_dict_is_not_a_valid_cursor() -> None:
    for watcher in ("LEDGER", "AGENTS", "STAKING", "VAULTS"):
        with pytest.raises(ValidationFailed):
            decode(watcher, {})


async def _store_contract(store: WatchStore) -> None:
    state = encode(LedgerCursor(since_ms=10, boundary_keys={"edge"}))
    assert await store.load_cursor("acct-a", "LEDGER") is None
    first = await store.save_cursor("acct-a", "LEDGER", state, None)
    assert first == 0
    loaded = await store.load_cursor("acct-a", "LEDGER")
    assert loaded is not None
    assert loaded.row_version == 0
    assert loaded.state["since_ms"] == 10
    second = await store.save_cursor("acct-a", "LEDGER", state, 0)
    assert second == 1
    with pytest.raises(CursorConflict) as stale:
        await store.save_cursor("acct-a", "LEDGER", state, 0)
    assert str(stale.value) == "cursor conflict"
    with pytest.raises(CursorConflict):
        await store.save_cursor("acct-a", "LEDGER", state, None)
    other = await store.save_cursor("acct-a", "AGENTS", encode(AgentCursor()), None)
    assert other == 0
    independent = await store.save_cursor("acct-b", "LEDGER", state, None)
    assert independent == 0

    assert await store.insert_alerts([_event(_KEY_A), _event(_KEY_B)], 100) == 2
    assert await store.insert_alerts([_event(_KEY_A)], 101) == 0
    assert await store.insert_alerts([_event(_KEY_A, account_ref="acct-other")], 102) == 1

    pending = await store.list_undelivered(10)
    assert [row.event_key for row in pending] == [_KEY_A, _KEY_B, _KEY_A]
    limited = await store.list_undelivered(1)
    assert len(limited) == 1
    assert limited[0].event_key == _KEY_A
    first_id = pending[0].id
    await store.record_attempt(first_id, 200)
    after_attempt = await store.list_undelivered(10)
    assert after_attempt[0].attempts == 1
    await store.mark_delivered(first_id, 300)
    left = await store.list_undelivered(10)
    assert first_id not in {row.id for row in left}
    await store.mark_delivered(first_id, 400)


@pytest.mark.asyncio
async def test_memory_store_contract() -> None:
    await _store_contract(MemoryWatchStore())


@pytest.mark.asyncio
async def test_crash_replay_does_not_duplicate_alerts() -> None:
    store = MemoryWatchStore()
    sink = StoreAlertSink(store, _clock)
    item = {
        "time": 30,
        "hash": "hash-a",
        "delta": {"type": "deposit", "usdc": "1.0"},
    }

    class _Reader:
        async def fetch(self, address: str, start_ms: int) -> object:
            del address, start_ms
            return [item]

    watcher = LedgerWatcher(_Reader(), sink, _clock)
    cursor = LedgerCursor(since_ms=1)
    first = await watcher.poll(_ACCOUNT, cursor)
    assert first.status is PollStatus.OK
    replay_cursor = LedgerCursor(since_ms=1)
    second = await watcher.poll(_ACCOUNT, replay_cursor)
    assert second.status is PollStatus.OK
    pending = await store.list_undelivered(10)
    assert len(pending) == 1


@pytest.mark.asyncio
async def test_store_failure_leaves_watcher_cursor_unchanged() -> None:
    class _FailStore(MemoryWatchStore):
        async def insert_alerts(self, events: list[WatchEvent], now_ms: int) -> int:
            del events, now_ms
            raise RuntimeError("store down")

    item = {
        "time": 30,
        "hash": "hash-a",
        "delta": {"type": "deposit", "usdc": "1.0"},
    }

    class _Reader:
        async def fetch(self, address: str, start_ms: int) -> object:
            del address, start_ms
            return [item]

    cursor = LedgerCursor(since_ms=1)
    watcher = LedgerWatcher(_Reader(), StoreAlertSink(_FailStore(), _clock), _clock)
    result = await watcher.poll(_ACCOUNT, cursor)
    assert result.status is PollStatus.SINK_FAILED
    assert cursor.since_ms == 1


def test_new_watch_sources_do_not_log_or_print_stored_values() -> None:
    for path in _SOURCE_FILES:
        text = path.read_text(encoding="utf-8")
        assert "float(" not in text
        if path.name == "sinks.py":
            continue
        assert "print(" not in text
        assert "logging" not in text
        assert "logger" not in text


def test_watch_migration_applies_alone() -> None:
    skip_without_test_database()
    database, url = create_watch_database()
    psycopg = psycopg_module()
    try:
        conn = psycopg.connect(url)
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM information_schema.tables "
                "WHERE table_name IN ('watch_cursors', 'watch_alerts')"
            ).fetchone()
            assert row is not None
            assert row[0] == 2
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
                "WHERE table_name IN ('watch_cursors', 'watch_alerts', 'pause_flags')"
            ).fetchone()
            assert row is not None
            assert row[0] == 3
        finally:
            conn.close()
    finally:
        drop_database(database)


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


@pytest.mark.asyncio
async def test_postgres_store_contract(watch_database_url: str) -> None:
    await _store_contract(PostgresWatchStore(_connect_factory(watch_database_url)))


def test_postgres_watch_sql_guards(watch_database_url: str) -> None:
    skip_without_test_database()
    url = watch_database_url
    psycopg = psycopg_module()
    conn = psycopg.connect(url)
    try:
        conn.execute(
            """
            INSERT INTO watch_cursors (
                account_ref, watcher, state, state_version, row_version, updated_ms
            ) VALUES (%s, %s, %s::jsonb, 1, 0, 0)
            """,
            ("acct-guard", "LEDGER", '{"v": 1}'),
        )
        conn.execute(
            """
            INSERT INTO watch_alerts (
                account_ref, kind, severity, event_time_ms, event_key, created_ms
            ) VALUES (%s, %s, %s, %s, %s, %s)
            """,
            ("acct-guard", "DEPOSIT", "LOW", 1, _KEY_C, 1),
        )
        conn.commit()
    finally:
        conn.close()

    _must_fail(url, "DELETE FROM watch_cursors")
    _must_fail(url, "TRUNCATE watch_cursors")
    _must_fail(url, "DELETE FROM watch_alerts")
    _must_fail(url, "TRUNCATE watch_alerts")
    _must_fail(url, "UPDATE watch_alerts SET kind = 'WITHDRAWAL'")
    _must_fail(url, "UPDATE watch_alerts SET severity = 'HIGH'")
    _must_fail(url, "UPDATE watch_alerts SET event_key = %s", (_KEY_A,))
    conn = psycopg.connect(url)
    try:
        conn.execute("UPDATE watch_alerts SET delivered_ms = 9 WHERE event_key = %s", (_KEY_C,))
        conn.commit()
    finally:
        conn.close()
    _must_fail(url, "UPDATE watch_alerts SET delivered_ms = NULL")
    conn = psycopg.connect(url)
    try:
        conn.execute("UPDATE watch_alerts SET attempts = 2 WHERE event_key = %s", (_KEY_C,))
        conn.commit()
    finally:
        conn.close()
    _must_fail(url, "UPDATE watch_alerts SET attempts = 1")
    _must_fail(
        url,
        "UPDATE watch_cursors SET state = %s::jsonb WHERE account_ref = %s",
        ('{"v": 1, "n": 2}', "acct-guard"),
    )
    oversized = '{"pad": "' + ("x" * 200001) + '"}'
    _must_fail(
        url,
        """
        INSERT INTO watch_cursors (
            account_ref, watcher, state, state_version, row_version, updated_ms
        ) VALUES (%s, %s, %s::jsonb, 1, 0, 0)
        """,
        ("acct-big", "LEDGER", oversized),
    )
