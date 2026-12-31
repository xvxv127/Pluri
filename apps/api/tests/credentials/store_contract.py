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


async def _put_pending(store, ref: str, venue: str, now: int, user: str = USER):
    account_id = await store.create_account(
        user,
        ref,
        "hyperliquid",
        venue,
        ExchangeEnvironment.TESTNET,
        "main",
        now,
    )
    record_id = uuid4()
    blob = sealed()
    await store.put(user, account_id, record_id, blob, SCHEMA, now)
    return account_id, record_id, blob


async def check_list_empty(store) -> None:
    assert await store.list_pending_ids(1) == []
    assert await store.list_active_expiries(1) == []
    assert await store.list_pending_ids(500) == []
    assert await store.list_active_expiries(500) == []


async def check_list_pending_order_limit_and_status(store) -> None:
    _, first, _ = await _put_pending(store, "acct-p1", "venue-p1", NOW)
    _, second, _ = await _put_pending(store, "acct-p2", "venue-p2", NOW + 1)
    _, third, _ = await _put_pending(store, "acct-p3", "venue-p3", NOW + 2, OTHER)
    assert await store.list_pending_ids(10) == [first, second, third]
    assert await store.list_pending_ids(2) == [first, second]
    await store.activate(first, NOW + 10_000, NOW + 3)
    assert first not in await store.list_pending_ids(10)
    assert await store.list_pending_ids(10) == [second, third]
    await store.invalidate(second, "GATE_FAILED", NOW + 4)
    assert await store.list_pending_ids(10) == [third]
    await store.revoke(OTHER, third, NOW + 5, "USER", OTHER)
    assert await store.list_pending_ids(10) == []


async def check_list_active_expiry_order_and_status(store) -> None:
    _, pending, pending_blob = await _put_pending(store, "acct-a0", "venue-a0", NOW)
    later_account, later, later_blob = await _put_pending(
        store, "acct-a1", "venue-a1", NOW + 1
    )
    sooner_account, sooner, sooner_blob = await _put_pending(
        store, "acct-a2", "venue-a2", NOW + 2
    )
    none_account, none_id, none_blob = await _put_pending(
        store, "acct-a3", "venue-a3", NOW + 3
    )
    _, invalid_id, _ = await _put_pending(store, "acct-a4", "venue-a4", NOW + 4)
    _, revoked_id, _ = await _put_pending(store, "acct-a5", "venue-a5", NOW + 5)
    await store.activate(later, NOW + 30_000, NOW + 10)
    await store.activate(sooner, NOW + 20_000, NOW + 11)
    await store.activate(none_id, None, NOW + 12)
    await store.activate(invalid_id, NOW + 15_000, NOW + 13)
    await store.invalidate(invalid_id, "GATE_FAILED", NOW + 14)
    await store.activate(revoked_id, NOW + 16_000, NOW + 15)
    await store.revoke(USER, revoked_id, NOW + 16, "USER", USER)
    found = await store.list_active_expiries(10)
    assert [item.credential_id for item in found] == [sooner, later, none_id]
    assert found[0].account_id == sooner_account
    assert found[0].user_id == USER
    assert found[0].agent_valid_until_ms == NOW + 20_000
    assert found[1].account_id == later_account
    assert found[1].agent_valid_until_ms == NOW + 30_000
    assert found[2].account_id == none_account
    assert found[2].agent_valid_until_ms is None
    limited = await store.list_active_expiries(2)
    assert [item.credential_id for item in limited] == [sooner, later]
    active_ids = {item.credential_id for item in found}
    assert pending not in active_ids
    assert invalid_id not in active_ids
    assert revoked_id not in active_ids
    blobs = (pending_blob, later_blob, sooner_blob, none_blob)
    for item in found:
        rendered = repr(item) + str(item)
        assert rendered == "ActiveExpiry()ActiveExpiry()"
        assert str(item.credential_id) not in rendered
        assert str(item.account_id) not in rendered
        assert item.user_id not in rendered
        assert not hasattr(item, "ciphertext")
        assert not hasattr(item, "nonce")
        assert not hasattr(item, "wrapped_dek")
        assert not hasattr(item, "external_account_ref")
        assert set(item.__dataclass_fields__) == {
            "credential_id",
            "account_id",
            "user_id",
            "agent_valid_until_ms",
        }
        for blob in blobs:
            assert blob.ciphertext.hex() not in rendered
            assert blob.nonce.hex() not in rendered
            assert blob.wrapped_dek.hex() not in rendered
            assert "venue-a" not in rendered
    assert "venue-a0" not in repr(found) + str(found)


async def check_list_rejects_bad_limits(store) -> None:
    for bad in (0, -1, 501, True, False):
        with pytest.raises(ValueError):
            await store.list_pending_ids(bad)
        with pytest.raises(ValueError):
            await store.list_active_expiries(bad)


async def check_audit_counts_groups_and_hides_secrets(store) -> None:
    with pytest.raises(ValueError):
        await store.audit_counts(-1)
    assert await store.audit_counts(NOW + 10_000) == []
    account_id = await _account(store)
    blob = sealed()
    record_id = uuid4()
    await store.put(USER, account_id, record_id, blob, SCHEMA, NOW)
    rows = await store.audit_counts(0)
    actions = {(item.actor_kind, item.action, item.account_id, item.user_id) for item in rows}
    assert ("USER", "CREATE_ACCOUNT", account_id, USER) in actions
    assert ("USER", "CREATE", account_id, USER) in actions
    rendered = repr(rows) + str(rows)
    for item in rows:
        rendered += repr(item) + str(item)
        assert repr(item) == "AuditCount()"
        assert str(item) == "AuditCount()"
        assert not hasattr(item, "detail_code")
        assert not hasattr(item, "actor_id")
        assert not hasattr(item, "credential_id")
        assert not hasattr(item, "ciphertext")
        assert not hasattr(item, "wrapped_dek")
        assert set(item.__dataclass_fields__) == {
            "actor_kind",
            "action",
            "account_id",
            "user_id",
            "count",
        }
        assert type(item.count) is int
    assert blob.ciphertext.hex() not in rendered
    assert blob.nonce.hex() not in rendered
    assert blob.wrapped_dek.hex() not in rendered
    assert "venue-1" not in rendered
    later = await store.audit_counts(NOW + 1)
    assert later == []


async def check_ambiguous_accounts_and_limits(store) -> None:
    with pytest.raises(ValueError):
        await store.list_ambiguous_accounts(0)
    with pytest.raises(ValueError):
        await store.list_ambiguous_accounts(501)
    assert await store.list_ambiguous_accounts(1) == []
    account_id = await _account(store)
    record_id = uuid4()
    await store.put(USER, account_id, record_id, sealed(), SCHEMA, NOW)
    assert await store.list_ambiguous_accounts(10) == []
    await store.activate(record_id, None, NOW + 1)
    assert await store.list_ambiguous_accounts(10) == []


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
    check_list_empty,
    check_list_pending_order_limit_and_status,
    check_list_active_expiry_order_and_status,
    check_list_rejects_bad_limits,
    check_audit_counts_groups_and_hides_secrets,
    check_ambiguous_accounts_and_limits,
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
    check_list_empty,
    check_list_pending_order_limit_and_status,
    check_list_active_expiry_order_and_status,
    check_list_rejects_bad_limits,
    check_audit_counts_groups_and_hides_secrets,
    check_ambiguous_accounts_and_limits,
]
