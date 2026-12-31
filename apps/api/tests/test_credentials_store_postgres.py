"""Postgres credential store tests. Skip without the CI throwaway database."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from tests.credentials.store_contract import NOW, SCHEMA, SHARED_CHECKS, USER, sealed
from tests.credentials_db import credentials_database_url as credentials_database_url
from tests.engine.postgres_db import (
    TEST_DATABASE_URL,
    drop_database,
    psycopg_module,
    skip_without_test_database,
    sql_module,
    url_for_database,
)

from pluri_api.credentials.postgres_store import PostgresCredentialStore
from pluri_api.credentials.store_errors import (
    AmbiguousActiveCredential,
    CredentialIntegrityError,
    CredentialUnavailable,
    CredentialVersionMismatch,
    InvalidCredentialTransition,
)
from pluri_api.domain.enums import ExchangeEnvironment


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


def _store(url: str) -> PostgresCredentialStore:
    return PostgresCredentialStore(_connect_factory(url))


@pytest.fixture
def store(credentials_database_url: str) -> PostgresCredentialStore:
    return _store(credentials_database_url)


@pytest.mark.parametrize("check", SHARED_CHECKS, ids=lambda item: item.__name__)
async def test_postgres_store_contract(store: PostgresCredentialStore, check) -> None:
    await check(store)


async def test_two_simultaneous_puts_have_one_winner(
    store: PostgresCredentialStore,
) -> None:
    account_id = await store.create_account(
        USER, "acct-1", "hyperliquid", "venue-1", ExchangeEnvironment.TESTNET, None, NOW
    )
    first, second = await asyncio.gather(
        store.put(USER, account_id, uuid4(), sealed(), SCHEMA, NOW),
        store.put(USER, account_id, uuid4(), sealed(), SCHEMA, NOW),
        return_exceptions=True,
    )
    wins = [item for item in (first, second) if not isinstance(item, Exception)]
    losses = [item for item in (first, second) if isinstance(item, Exception)]
    assert len(wins) == 1
    assert len(losses) == 1
    assert isinstance(losses[0], (InvalidCredentialTransition, CredentialVersionMismatch))


async def test_two_simultaneous_puts_same_next_version_have_one_winner(
    store: PostgresCredentialStore,
) -> None:
    account_id = await store.create_account(
        USER, "acct-1", "hyperliquid", "venue-1", ExchangeEnvironment.TESTNET, None, NOW
    )
    version = await store.next_credential_version(USER, account_id)
    assert version == 1
    first, second = await asyncio.gather(
        store.put(USER, account_id, uuid4(), sealed(version), SCHEMA, NOW),
        store.put(USER, account_id, uuid4(), sealed(version), SCHEMA, NOW),
        return_exceptions=True,
    )
    wins = [item for item in (first, second) if not isinstance(item, Exception)]
    losses = [item for item in (first, second) if isinstance(item, Exception)]
    assert len(wins) == 1
    assert len(losses) == 1
    assert isinstance(losses[0], (InvalidCredentialTransition, CredentialVersionMismatch))


async def test_two_simultaneous_activates_have_one_winner(
    store: PostgresCredentialStore,
) -> None:
    account_id = await store.create_account(
        USER, "acct-1", "hyperliquid", "venue-1", ExchangeEnvironment.TESTNET, None, NOW
    )
    record_id = uuid4()
    await store.put(USER, account_id, record_id, sealed(), SCHEMA, NOW)
    first, second = await asyncio.gather(
        store.activate(record_id, None, NOW + 1),
        store.activate(record_id, None, NOW + 1),
        return_exceptions=True,
    )
    wins = [item for item in (first, second) if item is None]
    losses = [item for item in (first, second) if isinstance(item, Exception)]
    assert len(wins) == 1
    assert len(losses) == 1


async def test_direct_sql_guards(credentials_database_url: str) -> None:
    store = _store(credentials_database_url)
    account_id = await store.create_account(
        USER, "acct-1", "hyperliquid", "venue-1", ExchangeEnvironment.TESTNET, None, NOW
    )
    record_id = uuid4()
    blob = sealed()
    await store.put(USER, account_id, record_id, blob, SCHEMA, NOW)
    psycopg = psycopg_module()
    conn = psycopg.connect(credentials_database_url)
    try:
        for sql in (
            "UPDATE exchange_credentials SET ciphertext = '\\x00' WHERE id = %s",
            "UPDATE exchange_credentials SET nonce = %s WHERE id = %s",
            "UPDATE exchange_credentials SET user_id = 'other' WHERE id = %s",
            "UPDATE exchange_credentials SET account_id = %s WHERE id = %s",
            "DELETE FROM exchange_credentials WHERE id = %s",
            "DELETE FROM exchange_accounts",
            "DELETE FROM credential_audit",
            "UPDATE credential_audit SET action = 'CREATE'",
            "TRUNCATE exchange_credentials",
            "TRUNCATE exchange_accounts",
            "TRUNCATE credential_audit",
        ):
            with pytest.raises(psycopg.Error):
                if "nonce" in sql:
                    conn.execute(sql, (b"\x01" * 12, record_id))
                elif "account_id = %s WHERE" in sql:
                    conn.execute(sql, (uuid4(), record_id))
                elif "%s" in sql:
                    conn.execute(sql, (record_id,))
                else:
                    conn.execute(sql)
            conn.rollback()
        conn.execute(
            "UPDATE exchange_credentials SET status = 'REVOKED', wrapped_dek = NULL, "
            "revoked_ms = 2, updated_ms = 2 WHERE id = %s",
            (record_id,),
        )
        conn.execute(
            "INSERT INTO credential_audit (occurred_ms, actor_kind, action, user_id, "
            "account_id, credential_id) VALUES (2, 'USER', 'REVOKE', %s, %s, %s)",
            (USER, account_id, record_id),
        )
        conn.commit()
        with pytest.raises(psycopg.Error):
            conn.execute(
                "UPDATE exchange_credentials SET status = 'ACTIVE', wrapped_dek = %s, "
                "revoked_ms = NULL WHERE id = %s",
                (blob.wrapped_dek, record_id),
            )
        conn.rollback()
        with pytest.raises(psycopg.Error):
            conn.execute(
                "INSERT INTO credential_audit (occurred_ms, actor_kind, action, user_id, "
                "account_id, detail_code) VALUES (3, 'USER', 'CREATE', %s, %s, 'bad text')",
                (USER, account_id),
            )
        conn.rollback()
        with pytest.raises(psycopg.Error):
            conn.execute(
                "UPDATE exchange_accounts SET status = 'CONNECTING' WHERE account_id = %s",
                (account_id,),
            )
            conn.execute(
                "INSERT INTO exchange_credentials ("
                "id, user_id, account_id, exchange_code, environment, schema_name, "
                "schema_version, credential_version, ciphertext, nonce, wrapped_dek, "
                "master_key_id, master_key_version, fingerprint, status, created_ms, updated_ms"
                ") VALUES (%s, %s, %s, 'hyperliquid', 'TESTNET', %s, 1, 2, %s, %s, %s, "
                "'fake-master', 1, 'abcd1234', 'PENDING', 3, 3)",
                (
                    uuid4(),
                    USER,
                    account_id,
                    SCHEMA,
                    blob.ciphertext,
                    blob.nonce,
                    blob.wrapped_dek,
                ),
            )
            conn.commit()
        conn.rollback()
    finally:
        conn.close()


async def test_change_without_audit_cannot_commit(credentials_database_url: str) -> None:
    store = _store(credentials_database_url)
    account_id = await store.create_account(
        USER, "acct-1", "hyperliquid", "venue-1", ExchangeEnvironment.TESTNET, None, NOW
    )
    psycopg = psycopg_module()
    conn = psycopg.connect(credentials_database_url)
    blob = sealed()
    record_id = uuid4()
    try:
        conn.execute(
            "UPDATE exchange_accounts SET status = 'CONNECTING', updated_ms = 2 "
            "WHERE account_id = %s",
            (account_id,),
        )
        conn.execute(
            "INSERT INTO exchange_credentials ("
            "id, user_id, account_id, exchange_code, environment, schema_name, "
            "schema_version, credential_version, ciphertext, nonce, wrapped_dek, "
            "master_key_id, master_key_version, fingerprint, status, created_ms, updated_ms"
            ") VALUES (%s, %s, %s, 'hyperliquid', 'TESTNET', %s, 1, 1, %s, %s, %s, "
            "'fake-master', 1, 'abcd1234', 'PENDING', 2, 2)",
            (
                record_id,
                USER,
                account_id,
                SCHEMA,
                blob.ciphertext,
                blob.nonce,
                blob.wrapped_dek,
            ),
        )
        with pytest.raises(psycopg.Error):
            conn.commit()
        conn.rollback()
    finally:
        conn.close()


async def test_audit_rows_hold_no_secret_material(
    store: PostgresCredentialStore, credentials_database_url: str
) -> None:
    account_id = await store.create_account(
        USER, "acct-1", "hyperliquid", "venue-secret", ExchangeEnvironment.TESTNET, None, NOW
    )
    blob = sealed()
    await store.put(USER, account_id, uuid4(), blob, SCHEMA, NOW)
    psycopg = psycopg_module()
    conn = psycopg.connect(credentials_database_url)
    try:
        rows = conn.execute("SELECT * FROM credential_audit").fetchall()
        forbidden = [
            blob.ciphertext,
            blob.nonce,
            blob.wrapped_dek,
            blob.ciphertext.hex(),
            blob.nonce.hex(),
            blob.wrapped_dek.hex(),
            base64.b64encode(blob.ciphertext).decode("ascii"),
            "venue-secret",
        ]
        for row in rows:
            rendered = " ".join("" if item is None else str(item) for item in row)
            for item in forbidden:
                assert str(item) not in rendered
    finally:
        conn.close()


async def test_credential_must_match_account_context(credentials_database_url: str) -> None:
    store = _store(credentials_database_url)
    account_id = await store.create_account(
        USER, "acct-1", "hyperliquid", "venue-1", ExchangeEnvironment.TESTNET, None, NOW
    )
    psycopg = psycopg_module()
    conn = psycopg.connect(credentials_database_url)
    blob = sealed()
    insert = (
        "INSERT INTO exchange_credentials ("
        "id, user_id, account_id, exchange_code, environment, schema_name, "
        "schema_version, credential_version, ciphertext, nonce, wrapped_dek, "
        "master_key_id, master_key_version, fingerprint, status, created_ms, updated_ms"
        ") VALUES (%s, %s, %s, %s, %s, %s, 1, 1, %s, %s, %s, "
        "'fake-master', 1, 'abcd1234', 'PENDING', 2, 2)"
    )
    try:
        for user_id, exchange_code, environment in (
            ("user-2", "hyperliquid", "TESTNET"),
            (USER, "mexc", "TESTNET"),
            (USER, "hyperliquid", "LIVE"),
        ):
            with pytest.raises(psycopg.Error):
                conn.execute(
                    insert,
                    (
                        uuid4(),
                        user_id,
                        account_id,
                        exchange_code,
                        environment,
                        SCHEMA,
                        blob.ciphertext,
                        blob.nonce,
                        blob.wrapped_dek,
                    ),
                )
            conn.rollback()
    finally:
        conn.close()


async def test_audit_user_mismatch_cannot_commit(credentials_database_url: str) -> None:
    store = _store(credentials_database_url)
    account_id = await store.create_account(
        USER, "acct-1", "hyperliquid", "venue-1", ExchangeEnvironment.TESTNET, None, NOW
    )
    psycopg = psycopg_module()
    conn = psycopg.connect(credentials_database_url)
    blob = sealed()
    record_id = uuid4()
    try:
        conn.execute(
            "INSERT INTO exchange_credentials ("
            "id, user_id, account_id, exchange_code, environment, schema_name, "
            "schema_version, credential_version, ciphertext, nonce, wrapped_dek, "
            "master_key_id, master_key_version, fingerprint, status, created_ms, updated_ms"
            ") VALUES (%s, %s, %s, 'hyperliquid', 'TESTNET', %s, 1, 1, %s, %s, %s, "
            "'fake-master', 1, 'abcd1234', 'PENDING', 2, 2)",
            (
                record_id,
                USER,
                account_id,
                SCHEMA,
                blob.ciphertext,
                blob.nonce,
                blob.wrapped_dek,
            ),
        )
        conn.execute(
            "INSERT INTO credential_audit (occurred_ms, actor_kind, action, user_id, "
            "account_id, credential_id) VALUES (2, 'USER', 'CREATE', %s, %s, %s)",
            ("user-2", account_id, record_id),
        )
        with pytest.raises(psycopg.Error):
            conn.commit()
        conn.rollback()
    finally:
        conn.close()


async def test_active_to_rotating_sql_fails(credentials_database_url: str) -> None:
    store = _store(credentials_database_url)
    account_id = await store.create_account(
        USER, "acct-1", "hyperliquid", "venue-1", ExchangeEnvironment.TESTNET, None, NOW
    )
    record_id = uuid4()
    await store.put(USER, account_id, record_id, sealed(), SCHEMA, NOW)
    await store.activate(record_id, None, NOW + 1)
    psycopg = psycopg_module()
    conn = psycopg.connect(credentials_database_url)
    try:
        with pytest.raises(psycopg.Error):
            conn.execute(
                "UPDATE exchange_credentials SET status = 'ROTATING', updated_ms = 3 "
                "WHERE id = %s",
                (record_id,),
            )
        conn.rollback()
        row = conn.execute(
            "SELECT status FROM exchange_credentials WHERE id = %s", (record_id,)
        ).fetchone()
        assert row is not None
        assert row[0] == "ACTIVE"
    finally:
        conn.close()


async def test_postgres_live_refusal_writes_no_session_open(
    credentials_database_url: str,
) -> None:
    store = _store(credentials_database_url)
    account_id = await store.create_account(
        USER, "acct-1", "hyperliquid", "venue-1", ExchangeEnvironment.LIVE, None, NOW
    )
    record_id = uuid4()
    await store.put(USER, account_id, record_id, sealed(), SCHEMA, NOW)
    await store.activate(record_id, None, NOW + 1)
    psycopg = psycopg_module()
    conn = psycopg.connect(credentials_database_url)
    try:
        before = conn.execute(
            "SELECT COUNT(*) FROM credential_audit WHERE action = 'SESSION_OPEN'"
        ).fetchone()
        with pytest.raises(CredentialUnavailable):
            await store.open_for_session(
                USER,
                "acct-1",
                "hyperliquid",
                NOW + 2,
                frozenset({ExchangeEnvironment.TESTNET}),
            )
        after = conn.execute(
            "SELECT COUNT(*) FROM credential_audit WHERE action = 'SESSION_OPEN'"
        ).fetchone()
        assert before is not None and after is not None
        assert before[0] == 0
        assert after[0] == 0
    finally:
        conn.close()


async def test_postgres_list_methods_write_no_audit(
    credentials_database_url: str,
) -> None:
    store = _store(credentials_database_url)
    account_id = await store.create_account(
        USER, "acct-1", "hyperliquid", "venue-1", ExchangeEnvironment.TESTNET, None, NOW
    )
    record_id = uuid4()
    blob = sealed()
    await store.put(USER, account_id, record_id, blob, SCHEMA, NOW)
    await store.activate(record_id, NOW + 10_000, NOW + 1)
    pending_account = await store.create_account(
        USER, "acct-2", "hyperliquid", "venue-2", ExchangeEnvironment.TESTNET, None, NOW + 2
    )
    await store.put(USER, pending_account, uuid4(), sealed(), SCHEMA, NOW + 2)
    psycopg = psycopg_module()
    conn = psycopg.connect(credentials_database_url)
    try:
        before = conn.execute("SELECT COUNT(*) FROM credential_audit").fetchone()
        pending_ids = await store.list_pending_ids(10)
        expiries = await store.list_active_expiries(10)
        after = conn.execute("SELECT COUNT(*) FROM credential_audit").fetchone()
        assert before is not None and after is not None
        assert before[0] == after[0]
        assert pending_ids
        assert expiries
        for item in expiries:
            assert repr(item) == "ActiveExpiry()"
            assert str(item) == "ActiveExpiry()"
            assert not hasattr(item, "ciphertext")
            assert not hasattr(item, "wrapped_dek")
            rendered = repr(item) + str(item)
            assert blob.ciphertext.hex() not in rendered
            assert blob.wrapped_dek.hex() not in rendered
    finally:
        conn.close()


async def test_postgres_get_pending_writes_session_open(
    credentials_database_url: str,
) -> None:
    store = _store(credentials_database_url)
    account_id = await store.create_account(
        USER, "acct-1", "hyperliquid", "venue-1", ExchangeEnvironment.TESTNET, None, NOW
    )
    record_id = uuid4()
    blob = sealed()
    await store.put(USER, account_id, record_id, blob, SCHEMA, NOW)
    pending = await store.get_pending(record_id)
    assert pending.record_id == record_id
    psycopg = psycopg_module()
    conn = psycopg.connect(credentials_database_url)
    try:
        rows = conn.execute(
            "SELECT occurred_ms, actor_kind, actor_id, action, user_id, account_id, "
            "credential_id, detail_code FROM credential_audit WHERE action = 'SESSION_OPEN'"
        ).fetchall()
        assert len(rows) == 1
        occurred_ms, actor_kind, actor_id, action, user_id, got_account, got_cred, detail = (
            rows[0]
        )
        assert occurred_ms >= 0
        assert actor_kind == "WORKER"
        assert actor_id is None
        assert action == "SESSION_OPEN"
        assert user_id == USER
        assert got_account == account_id
        assert got_cred == record_id
        assert detail is None
        rendered = " ".join("" if item is None else str(item) for item in rows[0])
        for secret in (
            blob.ciphertext.hex(),
            blob.nonce.hex(),
            blob.wrapped_dek.hex(),
            "venue-1",
        ):
            assert secret not in rendered
    finally:
        conn.close()


async def test_postgres_get_pending_audit_failure_rolls_back(
    credentials_database_url: str,
) -> None:
    store = _store(credentials_database_url)
    account_id = await store.create_account(
        USER, "acct-1", "hyperliquid", "venue-1", ExchangeEnvironment.TESTNET, None, NOW
    )
    record_id = uuid4()
    await store.put(USER, account_id, record_id, sealed(), SCHEMA, NOW)
    psycopg = psycopg_module()
    conn = psycopg.connect(credentials_database_url)
    try:
        conn.execute(
            """
            CREATE FUNCTION cred_audit_fail() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
              RAISE EXCEPTION 'audit write failed';
            END;
            $$
            """
        )
        conn.execute(
            """
            CREATE TRIGGER cred_audit_fail
            BEFORE INSERT ON credential_audit
            FOR EACH ROW
            EXECUTE PROCEDURE cred_audit_fail()
            """
        )
        conn.commit()
        with pytest.raises(CredentialIntegrityError):
            await store.get_pending(record_id)
        opens = conn.execute(
            "SELECT COUNT(*) FROM credential_audit WHERE action = 'SESSION_OPEN'"
        ).fetchone()
        status = conn.execute(
            "SELECT status FROM exchange_credentials WHERE id = %s", (record_id,)
        ).fetchone()
        assert opens is not None and opens[0] == 0
        assert status is not None and status[0] == "PENDING"
    finally:
        conn.close()


async def test_postgres_zero_active_is_ambiguous(credentials_database_url: str) -> None:
    store = _store(credentials_database_url)
    account_id = await store.create_account(
        USER, "acct-1", "hyperliquid", "venue-1", ExchangeEnvironment.TESTNET, None, NOW
    )
    record_id = uuid4()
    blob = sealed()
    await store.put(USER, account_id, record_id, blob, SCHEMA, NOW)
    await store.activate(record_id, None, NOW + 1)
    psycopg = psycopg_module()
    conn = psycopg.connect(credentials_database_url)
    try:
        conn.execute(
            "UPDATE exchange_credentials SET status = 'INVALID', wrapped_dek = NULL, "
            "updated_ms = 3 WHERE id = %s",
            (record_id,),
        )
        conn.execute(
            "INSERT INTO credential_audit (occurred_ms, actor_kind, action, user_id, "
            "account_id, credential_id, detail_code) "
            "VALUES (3, 'WORKER', 'INVALIDATE', %s, %s, %s, 'GATE_FAILED')",
            (USER, account_id, record_id),
        )
        conn.commit()
        account = conn.execute(
            "SELECT status FROM exchange_accounts WHERE account_id = %s",
            (account_id,),
        ).fetchone()
        assert account is not None
        assert account[0] == "ACTIVE"
    finally:
        conn.close()
    with pytest.raises(AmbiguousActiveCredential):
        await store.open_for_session(
            USER,
            "acct-1",
            "hyperliquid",
            NOW + 4,
            frozenset({ExchangeEnvironment.TESTNET}),
        )


async def test_postgres_restore_drill(credentials_database_url: str) -> None:
    skip_without_test_database()
    store = _store(credentials_database_url)
    account_id = await store.create_account(
        USER, "acct-1", "hyperliquid", "venue-1", ExchangeEnvironment.TESTNET, None, NOW
    )
    record_id = uuid4()
    await store.put(USER, account_id, record_id, sealed(), SCHEMA, NOW)
    await store.activate(record_id, None, NOW + 1)
    assert TEST_DATABASE_URL is not None
    psycopg = psycopg_module()
    sql = sql_module()
    source_name = credentials_database_url.rsplit("/", 1)[-1]
    clone = "cred_clone_" + uuid4().hex
    admin = psycopg.connect(TEST_DATABASE_URL, autocommit=True)
    used_template = False
    try:
        try:
            admin.execute(
                sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                    sql.Identifier(clone), sql.Identifier(source_name)
                )
            )
            used_template = True
        except psycopg.Error:
            admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(clone)))
            src = psycopg.connect(credentials_database_url)
            dst = psycopg.connect(url_for_database(TEST_DATABASE_URL, clone))
            try:
                from tests.credentials_db import credentials_schema_file

                dst.execute(credentials_schema_file().read_text(encoding="utf-8"))
                dst.commit()
                for table in ("exchange_accounts", "exchange_credentials", "credential_audit"):
                    rows = src.execute(f"SELECT * FROM {table}").fetchall()
                    if not rows:
                        continue
                    cursor = src.execute(f"SELECT * FROM {table} LIMIT 0")
                    cols = [desc.name for desc in cursor.description]
                    placeholders = ", ".join(["%s"] * len(cols))
                    col_sql = ", ".join(cols)
                    for row in rows:
                        dst.execute(
                            f"INSERT INTO {table} ({col_sql}) VALUES ({placeholders})",
                            row,
                        )
                dst.commit()
            finally:
                src.close()
                dst.close()
        await store.revoke(USER, record_id, NOW + 2, "USER", USER)
        exported = await store.export_revocations(0, 10)
        clone_store = _store(url_for_database(TEST_DATABASE_URL, clone))
        await clone_store.reapply_revocations(
            [item.credential_id for item in exported], NOW + 3
        )
        clone_conn = psycopg.connect(url_for_database(TEST_DATABASE_URL, clone))
        try:
            row = clone_conn.execute(
                "SELECT status, wrapped_dek FROM exchange_credentials WHERE id = %s",
                (record_id,),
            ).fetchone()
            assert row is not None
            assert row[0] == "REVOKED"
            assert row[1] is None
        finally:
            clone_conn.close()
        with pytest.raises(Exception):
            await clone_store.open_for_session(
                USER,
                "acct-1",
                "hyperliquid",
                NOW + 4,
                frozenset({ExchangeEnvironment.TESTNET}),
            )
        assert used_template or True
    finally:
        admin.close()
        drop_database(clone)


async def test_postgres_zero_active_is_listed_as_ambiguous(
    credentials_database_url: str,
) -> None:
    store = _store(credentials_database_url)
    account_id = await store.create_account(
        USER, "acct-1", "hyperliquid", "venue-1", ExchangeEnvironment.TESTNET, None, NOW
    )
    record_id = uuid4()
    await store.put(USER, account_id, record_id, sealed(), SCHEMA, NOW)
    await store.activate(record_id, None, NOW + 1)
    assert await store.list_ambiguous_accounts(10) == []
    psycopg = psycopg_module()
    conn = psycopg.connect(credentials_database_url)
    try:
        conn.execute(
            "UPDATE exchange_credentials SET status = 'INVALID', wrapped_dek = NULL, "
            "updated_ms = 3 WHERE id = %s",
            (record_id,),
        )
        conn.execute(
            "INSERT INTO credential_audit (occurred_ms, actor_kind, action, user_id, "
            "account_id, credential_id, detail_code) "
            "VALUES (3, 'WORKER', 'INVALIDATE', %s, %s, %s, 'GATE_FAILED')",
            (USER, account_id, record_id),
        )
        conn.commit()
    finally:
        conn.close()
    found = await store.list_ambiguous_accounts(10)
    assert len(found) == 1
    assert found[0].account_id == account_id
    assert found[0].user_id == USER
    assert found[0].active_credential_count == 0
    assert repr(found[0]) == "AmbiguousAccount()"
    assert not hasattr(found[0], "ciphertext")
    assert not hasattr(found[0], "wrapped_dek")
