"""Shared credential-store contract. Importable by memory and Postgres tests."""

from __future__ import annotations

import os
from uuid import uuid4

import pytest

from pluri_api.credentials.envelope import SealedSecret
from pluri_api.credentials.store_errors import (
    AccountAlreadyConnected,
    CredentialNotFound,
    CredentialUnavailable,
    CredentialVersionMismatch,
    InjectedAuditFailure,
    InvalidCredentialTransition,
)
from pluri_api.domain.enums import AccountStatus, ExchangeEnvironment

USER = "user-1"
OTHER = "user-2"
NOW = 1_000
SCHEMA = "hyperliquid.agent.v1"
TESTNET_ONLY = frozenset({ExchangeEnvironment.TESTNET})


async def open_session(store, user: str = USER, ref: str = "acct-1", now: int = NOW):
    return await store.open_for_session(user, ref, "hyperliquid", now, TESTNET_ONLY)


def sealed(version: int = 1) -> SealedSecret:
    return SealedSecret(
        ciphertext=os.urandom(32),
        nonce=os.urandom(12),
        wrapped_dek=os.urandom(60),
        master_key_id="fake-master",
        master_key_version=1,
        fingerprint="abcd1234",
        schema_version=1,
        credential_version=version,
    )


async def _account(store, user: str = USER, ref: str = "acct-1", venue: str = "venue-1"):
    return await store.create_account(
        user,
        ref,
        "hyperliquid",
        venue,
        ExchangeEnvironment.TESTNET,
        "main",
        NOW,
    )


async def check_full_lifecycle(store) -> None:
    account_id = await _account(store)
    record_id = uuid4()
    blob = sealed()
    meta = await store.put(USER, account_id, record_id, blob, SCHEMA, NOW)
    assert meta.credential_status == "PENDING"
    assert meta.account_status is AccountStatus.CONNECTING
    pending = await store.get_pending(record_id)
    assert pending.record_id == record_id
    assert pending.account_ref == "acct-1"
    assert pending.external_account_ref == "venue-1"
    assert pending.schema_name == SCHEMA
    await store.activate(record_id, NOW + 10_000, NOW + 1)
    opened = await open_session(store, USER, "acct-1", NOW + 2)
    assert opened.record_id == record_id
    assert opened.sealed.fingerprint == blob.fingerprint
    assert opened.account_ref == "acct-1"
    assert opened.external_account_ref == "venue-1"
    assert opened.schema_name == SCHEMA
    assert opened.agent_valid_until_ms == NOW + 10_000
    rendered = repr(opened) + str(opened)
    assert rendered == "StoredCredentialForSession()StoredCredentialForSession()"
    assert "acct-1" not in rendered
    assert "venue-1" not in rendered
    await store.revoke(USER, record_id, NOW + 3, "USER", USER)
    with pytest.raises(CredentialUnavailable):
        await open_session(store, USER, "acct-1", NOW + 4)


async def check_metadata_hides_secrets(store) -> None:
    account_id = await _account(store)
    blob = sealed()
    await store.put(USER, account_id, uuid4(), blob, SCHEMA, NOW)
    rows = await store.list_metadata(USER)
    rendered = repr(rows) + str(rows)
    for item in rows:
        rendered += repr(item) + str(item)
        assert not hasattr(item, "ciphertext")
        assert not hasattr(item, "nonce")
        assert not hasattr(item, "wrapped_dek")
        assert not hasattr(item, "external_account_ref")
    assert blob.ciphertext.hex() not in rendered
    assert blob.nonce.hex() not in rendered
    assert blob.wrapped_dek.hex() not in rendered
    assert "venue-1" not in rendered


async def check_cross_user_is_not_found(store) -> None:
    account_id = await _account(store)
    record_id = uuid4()
    await store.put(USER, account_id, record_id, sealed(), SCHEMA, NOW)
    assert await store.list_metadata(OTHER) == []
    with pytest.raises(CredentialNotFound):
        await store.put(OTHER, account_id, uuid4(), sealed(), SCHEMA, NOW)
    with pytest.raises(CredentialNotFound):
        await store.revoke(OTHER, record_id, NOW, "USER", OTHER)
    with pytest.raises(CredentialNotFound):
        await open_session(store, OTHER, "acct-1", NOW)


async def check_venue_slot_rules(store) -> None:
    first = await _account(store, USER, "acct-1", "venue-shared")
    await store.put(USER, first, uuid4(), sealed(), SCHEMA, NOW)
    second = await _account(store, OTHER, "acct-2", "venue-shared")
    with pytest.raises(AccountAlreadyConnected):
        await store.put(OTHER, second, uuid4(), sealed(), SCHEMA, NOW)
    pending = (await store.list_metadata(USER))[0]
    assert pending.credential_id is not None
    await store.invalidate(pending.credential_id, "GATE_FAILED", NOW + 1)
    await store.put(OTHER, second, uuid4(), sealed(), SCHEMA, NOW + 2)
    other_meta = (await store.list_metadata(OTHER))[0]
    assert other_meta.credential_status == "PENDING"


async def check_disconnected_frees_slot(store) -> None:
    first = await _account(store, USER, "acct-1", "venue-free")
    record_id = uuid4()
    await store.put(USER, first, record_id, sealed(), SCHEMA, NOW)
    await store.activate(record_id, None, NOW + 1)
    await store.revoke(USER, record_id, NOW + 2, "USER", USER)
    second = await _account(store, OTHER, "acct-2", "venue-free")
    await store.put(OTHER, second, uuid4(), sealed(), SCHEMA, NOW + 3)
    assert (await store.list_metadata(OTHER))[0].credential_status == "PENDING"


async def check_one_pending_and_one_active(store) -> None:
    account_id = await _account(store)
    first = uuid4()
    await store.put(USER, account_id, first, sealed(), SCHEMA, NOW)
    with pytest.raises(InvalidCredentialTransition):
        await store.put(USER, account_id, uuid4(), sealed(2), SCHEMA, NOW)
    await store.activate(first, None, NOW + 1)
    with pytest.raises(InvalidCredentialTransition):
        await store.put(USER, account_id, uuid4(), sealed(2), SCHEMA, NOW + 2)


async def check_open_refuses_non_active(store) -> None:
    account_id = await _account(store)
    with pytest.raises((CredentialUnavailable, CredentialNotFound)):
        await open_session(store, USER, "acct-1", NOW)
    record_id = uuid4()
    await store.put(USER, account_id, record_id, sealed(), SCHEMA, NOW)
    with pytest.raises(CredentialUnavailable):
        await open_session(store, USER, "acct-1", NOW + 1)
    await store.invalidate(record_id, "GATE_FAILED", NOW + 2)
    with pytest.raises(CredentialUnavailable):
        await open_session(store, USER, "acct-1", NOW + 3)


async def check_wrapped_key_destroyed(store) -> None:
    account_id = await _account(store)
    record_id = uuid4()
    await store.put(USER, account_id, record_id, sealed(), SCHEMA, NOW)
    await store.invalidate(record_id, "GATE_FAILED", NOW + 1)
    with pytest.raises(CredentialNotFound):
        await store.get_pending(record_id)
    await store.revoke(USER, record_id, NOW + 2, "USER", USER)
    with pytest.raises(InvalidCredentialTransition):
        await store.activate(record_id, None, NOW + 3)


async def check_expire_pending(store) -> None:
    account_id = await _account(store, venue="venue-expire")
    record_id = uuid4()
    await store.put(USER, account_id, record_id, sealed(), SCHEMA, NOW)
    assert await store.expire_pending(NOW + 50, 10) == 1
    with pytest.raises(CredentialNotFound):
        await store.get_pending(record_id)
    other = await _account(store, OTHER, "acct-2", "venue-expire")
    await store.put(OTHER, other, uuid4(), sealed(), SCHEMA, NOW + 60)


async def check_reconnect_after_revoke(store) -> None:
    account_id = await _account(store)
    first = uuid4()
    await store.put(USER, account_id, first, sealed(), SCHEMA, NOW)
    await store.activate(first, None, NOW + 1)
    await store.revoke(USER, first, NOW + 2, "USER", USER)
    assert await store.next_credential_version(USER, account_id) == 2
    second = uuid4()
    blob = sealed(2)
    meta = await store.put(USER, account_id, second, blob, SCHEMA, NOW + 3)
    assert meta.credential_status == "PENDING"
    assert meta.account_status is AccountStatus.CONNECTING
    await store.activate(second, None, NOW + 4)
    opened = await open_session(store, USER, "acct-1", NOW + 5)
    assert opened.record_id == second
    assert opened.credential_version == 2
    assert opened.sealed.fingerprint == blob.fingerprint
    assert (await store.list_metadata(USER))[0].account_status is AccountStatus.ACTIVE


async def check_reconnect_version_one_refused(store) -> None:
    account_id = await _account(store)
    first = uuid4()
    await store.put(USER, account_id, first, sealed(), SCHEMA, NOW)
    await store.activate(first, None, NOW + 1)
    await store.revoke(USER, first, NOW + 2, "USER", USER)
    with pytest.raises(CredentialVersionMismatch):
        await store.put(USER, account_id, uuid4(), sealed(1), SCHEMA, NOW + 3)
    assert (await store.list_metadata(USER))[0].account_status is AccountStatus.DISCONNECTED


async def check_invalid_then_next_version(store) -> None:
    account_id = await _account(store)
    first = uuid4()
    await store.put(USER, account_id, first, sealed(), SCHEMA, NOW)
    await store.invalidate(first, "GATE_FAILED", NOW + 1)
    assert await store.next_credential_version(USER, account_id) == 2
    second = uuid4()
    meta = await store.put(USER, account_id, second, sealed(2), SCHEMA, NOW + 2)
    assert meta.credential_status == "PENDING"
    assert meta.credential_id == second


async def check_next_version_cross_user(store) -> None:
    account_id = await _account(store)
    with pytest.raises(CredentialNotFound):
        await store.next_credential_version(OTHER, account_id)


async def check_live_environment_refused_before_audit(store) -> None:
    account_id = await store.create_account(
        USER,
        "acct-1",
        "hyperliquid",
        "venue-1",
        ExchangeEnvironment.LIVE,
        "main",
        NOW,
    )
    record_id = uuid4()
    await store.put(USER, account_id, record_id, sealed(), SCHEMA, NOW)
    await store.activate(record_id, None, NOW + 1)
    with pytest.raises(CredentialUnavailable) as caught:
        await store.open_for_session(USER, "acct-1", "hyperliquid", NOW + 2, TESTNET_ONLY)
    assert type(caught.value) is CredentialUnavailable
    opened = await store.open_for_session(
        USER,
        "acct-1",
        "hyperliquid",
        NOW + 3,
        frozenset({ExchangeEnvironment.LIVE}),
    )
    assert opened.environment is ExchangeEnvironment.LIVE


async def check_memory_audit_failure(store) -> None:
    account_id = await _account(store)
    record_id = uuid4()
    await store.put(USER, account_id, record_id, sealed(), SCHEMA, NOW)
    await store.activate(record_id, None, NOW + 1)
    store.arm_audit_failure()
    with pytest.raises(InjectedAuditFailure):
        await open_session(store, USER, "acct-1", NOW + 2)
    opened = await open_session(store, USER, "acct-1", NOW + 3)
    assert opened.record_id == record_id


async def check_memory_restore_drill(store) -> None:
    account_id = await _account(store)
    record_id = uuid4()
    await store.put(USER, account_id, record_id, sealed(), SCHEMA, NOW)
    await store.activate(record_id, None, NOW + 1)
    clone = store.snapshot()
    await store.revoke(USER, record_id, NOW + 2, "USER", USER)
    exported = await store.export_revocations(0, 10)
    ids = [item.credential_id for item in exported]
    assert record_id in ids
    await clone.reapply_revocations(ids, NOW + 3)
    row = clone.credential_row(record_id)
    assert row is not None
    assert row.status == "REVOKED"
    assert row.wrapped_dek is None
    with pytest.raises(CredentialUnavailable):
        await open_session(clone, USER, "acct-1", NOW + 4)


MEMORY_CHECKS = [
    check_full_lifecycle,
    check_metadata_hides_secrets,
    check_cross_user_is_not_found,
    check_venue_slot_rules,
    check_disconnected_frees_slot,
    check_one_pending_and_one_active,
    check_open_refuses_non_active,
    check_wrapped_key_destroyed,
    check_expire_pending,
    check_reconnect_after_revoke,
    check_reconnect_version_one_refused,
    check_invalid_then_next_version,
    check_next_version_cross_user,
    check_live_environment_refused_before_audit,
    check_memory_audit_failure,
    check_memory_restore_drill,
]

SHARED_CHECKS = [
    check_full_lifecycle,
    check_metadata_hides_secrets,
    check_cross_user_is_not_found,
    check_venue_slot_rules,
    check_disconnected_frees_slot,
    check_one_pending_and_one_active,
    check_open_refuses_non_active,
    check_wrapped_key_destroyed,
    check_expire_pending,
    check_reconnect_after_revoke,
    check_reconnect_version_one_refused,
    check_invalid_then_next_version,
    check_next_version_cross_user,
    check_live_environment_refused_before_audit,
]
