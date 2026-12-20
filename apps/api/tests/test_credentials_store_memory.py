"""In-memory credential store contract. Always runs."""

from uuid import uuid4

import pytest
from tests.credentials.store_contract import MEMORY_CHECKS, NOW, SCHEMA, USER, sealed

from pluri_api.credentials.memory_store import InMemoryCredentialStore
from pluri_api.credentials.store_errors import (
    AmbiguousActiveCredential,
    CredentialUnavailable,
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
