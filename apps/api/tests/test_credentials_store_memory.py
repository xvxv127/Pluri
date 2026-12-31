"""In-memory credential store contract. Always runs."""

from uuid import uuid4

import pytest
from tests.credentials.store_contract import MEMORY_CHECKS, NOW, SCHEMA, USER, sealed

from pluri_api.credentials.memory_store import InMemoryCredentialStore
from pluri_api.credentials.store_errors import (
    AmbiguousActiveCredential,
    CredentialUnavailable,
    InjectedAuditFailure,
    InvalidCredentialTransition,
)
from pluri_api.domain.enums import ExchangeEnvironment


@pytest.mark.parametrize("check", MEMORY_CHECKS, ids=lambda item: item.__name__)
async def test_memory_store_contract(check) -> None:
    await check(InMemoryCredentialStore())


async def test_memory_refuses_active_to_rotating() -> None:
    store = InMemoryCredentialStore()
    account_id = await store.create_account(
        USER, "acct-1", "hyperliquid", "venue-1", ExchangeEnvironment.TESTNET, None, NOW
    )
    record_id = uuid4()
    await store.put(USER, account_id, record_id, sealed(), SCHEMA, NOW)
    await store.activate(record_id, None, NOW + 1)
    row = store.credential_row(record_id)
    assert row is not None
    with pytest.raises(InvalidCredentialTransition):
        store._transition(row, "ROTATING", NOW + 2, destroy=False, revoked=False)
    assert row.status == "ACTIVE"


async def test_memory_ambiguous_zero_active() -> None:
    store = InMemoryCredentialStore()
    account_id = await store.create_account(
        USER, "acct-1", "hyperliquid", "venue-1", ExchangeEnvironment.TESTNET, None, NOW
    )
    record_id = uuid4()
    await store.put(USER, account_id, record_id, sealed(), SCHEMA, NOW)
    await store.activate(record_id, None, NOW + 1)
    store.force_zero_active_for_test(account_id)
    found = await store.list_ambiguous_accounts(10)
    assert len(found) == 1
    assert found[0].account_id == account_id
    assert found[0].active_credential_count == 0
    assert repr(found[0]) == "AmbiguousAccount()"
    with pytest.raises(AmbiguousActiveCredential):
        await store.open_for_session(
            USER, "acct-1", "hyperliquid", NOW + 2, frozenset({ExchangeEnvironment.TESTNET})
        )


async def test_memory_ambiguous_two_active() -> None:
    store = InMemoryCredentialStore()
    account_id = await store.create_account(
        USER, "acct-1", "hyperliquid", "venue-1", ExchangeEnvironment.TESTNET, None, NOW
    )
    record_id = uuid4()
    await store.put(USER, account_id, record_id, sealed(), SCHEMA, NOW)
    await store.activate(record_id, None, NOW + 1)
    store.force_two_active_for_test(account_id)
    found = await store.list_ambiguous_accounts(10)
    assert len(found) == 1
    assert found[0].active_credential_count == 2
    with pytest.raises(AmbiguousActiveCredential):
        await store.open_for_session(
            USER, "acct-1", "hyperliquid", NOW + 2, frozenset({ExchangeEnvironment.TESTNET})
        )


async def test_memory_live_refusal_writes_no_session_open() -> None:
    store = InMemoryCredentialStore()
    account_id = await store.create_account(
        USER, "acct-1", "hyperliquid", "venue-1", ExchangeEnvironment.LIVE, None, NOW
    )
    record_id = uuid4()
    await store.put(USER, account_id, record_id, sealed(), SCHEMA, NOW)
    await store.activate(record_id, None, NOW + 1)
    before = [row.action for row in store.audit_rows()]
    with pytest.raises(CredentialUnavailable):
        await store.open_for_session(
            USER, "acct-1", "hyperliquid", NOW + 2, frozenset({ExchangeEnvironment.TESTNET})
        )
    after = [row.action for row in store.audit_rows()]
    assert after == before
    assert "SESSION_OPEN" not in after


async def test_memory_get_pending_writes_session_open() -> None:
    store = InMemoryCredentialStore()
    account_id = await store.create_account(
        USER, "acct-1", "hyperliquid", "venue-1", ExchangeEnvironment.TESTNET, None, NOW
    )
    record_id = uuid4()
    blob = sealed()
    await store.put(USER, account_id, record_id, blob, SCHEMA, NOW)
    pending = await store.get_pending(record_id)
    assert pending.record_id == record_id
    opens = [row for row in store.audit_rows() if row.action == "SESSION_OPEN"]
    assert len(opens) == 1
    row = opens[0]
    assert row.actor_kind == "WORKER"
    assert row.actor_id is None
    assert row.user_id == USER
    assert row.account_id == account_id
    assert row.credential_id == record_id
    assert row.detail_code is None
    assert row.occurred_ms >= 0
    rendered = " ".join(
        str(item)
        for item in (
            row.id,
            row.occurred_ms,
            row.actor_kind,
            row.actor_id,
            row.action,
            row.user_id,
            row.account_id,
            row.credential_id,
            row.detail_code,
        )
    )
    for secret in (
        blob.ciphertext.hex(),
        blob.nonce.hex(),
        blob.wrapped_dek.hex(),
        "venue-1",
    ):
        assert secret not in rendered
    await store.get_pending(record_id)
    opens_again = [item for item in store.audit_rows() if item.action == "SESSION_OPEN"]
    assert len(opens_again) == 2


async def test_memory_get_pending_audit_failure_returns_nothing() -> None:
    store = InMemoryCredentialStore()
    account_id = await store.create_account(
        USER, "acct-1", "hyperliquid", "venue-1", ExchangeEnvironment.TESTNET, None, NOW
    )
    record_id = uuid4()
    await store.put(USER, account_id, record_id, sealed(), SCHEMA, NOW)
    before = list(store.audit_rows())
    store.arm_audit_failure()
    with pytest.raises(InjectedAuditFailure):
        await store.get_pending(record_id)
    assert store.audit_rows() == before
    stored = store.credential_row(record_id)
    assert stored is not None
    assert stored.status == "PENDING"
    pending = await store.get_pending(record_id)
    assert pending.record_id == record_id


async def test_memory_list_methods_write_no_audit() -> None:
    store = InMemoryCredentialStore()
    account_id = await store.create_account(
        USER, "acct-1", "hyperliquid", "venue-1", ExchangeEnvironment.TESTNET, None, NOW
    )
    record_id = uuid4()
    await store.put(USER, account_id, record_id, sealed(), SCHEMA, NOW)
    await store.activate(record_id, NOW + 10_000, NOW + 1)
    pending_account = await store.create_account(
        USER, "acct-2", "hyperliquid", "venue-2", ExchangeEnvironment.TESTNET, None, NOW + 2
    )
    await store.put(USER, pending_account, uuid4(), sealed(), SCHEMA, NOW + 2)
    before = list(store.audit_rows())
    pending_ids = await store.list_pending_ids(10)
    expiries = await store.list_active_expiries(10)
    assert pending_ids
    assert expiries
    assert store.audit_rows() == before
    for item in expiries:
        assert repr(item) == "ActiveExpiry()"
        assert str(item) == "ActiveExpiry()"
