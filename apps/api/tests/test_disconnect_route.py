"""Disconnect HTTP route. Fake JWKS, memory store. No network."""

from __future__ import annotations

import asyncio
import logging
import os
from uuid import UUID, uuid4

import pytest
from eth_account import Account
from fastapi.testclient import TestClient
from tests.test_auth import _NOW, _claims, _Ec, _sign_es256
from tests.test_auth_wiring import _JWKS_URL, _Clock, _JwksState

from pluri_api.config import Settings
from pluri_api.credentials.account_service import AccountDisconnector, DisconnectTemporary
from pluri_api.credentials.envelope import SealedSecret
from pluri_api.credentials.memory_store import InMemoryCredentialStore
from pluri_api.credentials.store_errors import CredentialStorageBusy
from pluri_api.domain.enums import AccountStatus, ExchangeEnvironment
from pluri_api.main import create_app

_ISSUER = "https://example.supabase.co/auth/v1"


def _fresh_key() -> tuple[str, str]:
    account = Account.create()
    key = "0x" + account.key.hex().removeprefix("0x")
    return key, account.address


def _settings() -> Settings:
    return Settings(
        _env_file=None,
        app_version="0.1.0",
        environment="test",
        pluri_supabase_issuer=_ISSUER,
        pluri_supabase_jwks_url=_JWKS_URL,
        pluri_connect_enabled=False,
    )


def _token(ec_key: _Ec, **overrides: object) -> str:
    payload = {
        "aal": "aal2",
        "amr": [{"method": "totp", "timestamp": _NOW - 10}],
        "sub": "user-one",
    }
    payload.update(overrides)
    return _sign_es256(
        ec_key.private,
        {"alg": "ES256", "kid": "ec-1", "typ": "JWT"},
        _claims(**payload),
    )


def _sealed() -> SealedSecret:
    return SealedSecret(
        ciphertext=os.urandom(32),
        nonce=os.urandom(12),
        wrapped_dek=os.urandom(60),
        master_key_id="fake-master",
        master_key_version=1,
        fingerprint="abcd1234",
        schema_version=1,
        credential_version=1,
    )


def _client(
    *,
    store: InMemoryCredentialStore | None = None,
    disconnector: object | None = None,
    clock: _Clock | None = None,
    with_list: bool = False,
) -> tuple[TestClient, _Ec, InMemoryCredentialStore | None]:
    ec_key = _Ec()
    state = _JwksState({"keys": [ec_key.jwk]})
    chosen_store = store
    chosen = disconnector
    if chosen is None and chosen_store is None:
        chosen_store = InMemoryCredentialStore()
    if chosen is None and chosen_store is not None:
        chosen = AccountDisconnector(chosen_store, lambda: _NOW * 1000)
    app = create_app(
        _settings(),
        jwks_transport=state.transport(),
        clock=clock or _Clock(),
        account_disconnector=chosen,  # type: ignore[arg-type]
        account_list_reader=chosen_store if with_list else None,
    )
    return TestClient(app), ec_key, chosen_store


def _post(client: TestClient, token: str | None, account_id: str, **kwargs: object):
    headers = {}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    extra = kwargs.pop("headers", None)
    if isinstance(extra, dict):
        headers.update(extra)
    return client.post(
        f"/v1/accounts/{account_id}/disconnect",
        headers=headers,
        **kwargs,
    )


async def _connect_account(
    store: InMemoryCredentialStore,
    user_id: str,
    account_ref: str,
    master_address: str,
) -> tuple[UUID, UUID]:
    account_id = await store.create_account(
        user_id,
        account_ref,
        "hyperliquid",
        master_address,
        ExchangeEnvironment.TESTNET,
        "desk",
        _NOW * 1000,
    )
    credential_id = uuid4()
    await store.put(
        user_id,
        account_id,
        credential_id,
        _sealed(),
        "hyperliquid.agent.v1",
        _NOW * 1000,
    )
    return account_id, credential_id


def _secrets_hidden(blob: str, *values: str) -> None:
    for value in values:
        if value:
            assert value not in blob
        bare = value.removeprefix("0x")
        if len(bare) >= 16:
            assert bare not in blob


def test_disconnect_route_absent_without_disconnector() -> None:
    ec_key = _Ec()
    app = create_app(
        _settings(),
        jwks_transport=_JwksState({"keys": [ec_key.jwk]}).transport(),
        clock=_Clock(),
    )
    response = TestClient(app).post(
        f"/v1/accounts/{uuid4()}/disconnect",
        headers={"Authorization": f"Bearer {_token(ec_key)}"},
    )
    assert response.status_code == 404


def test_disconnect_auth_gates() -> None:
    client, ec_key, _store = _client()
    account_id = str(uuid4())
    missing = _post(client, None, account_id)
    aal1 = _post(client, _token(ec_key, aal="aal1"), account_id)
    stale = _post(
        client,
        _token(ec_key, amr=[{"method": "totp", "timestamp": _NOW - 400}]),
        account_id,
    )
    malformed_anon = _post(client, None, "not-a-uuid")
    assert missing.status_code == 401
    assert missing.json() == {"error": "unauthorized"}
    assert aal1.status_code == 403
    assert aal1.json() == {"error": "mfa_required"}
    assert stale.status_code == 403
    assert stale.json() == {"error": "recent_login_required"}
    assert malformed_anon.status_code == 401


def test_user_a_cannot_disconnect_user_b() -> None:
    store = InMemoryCredentialStore()
    _agent_b, master_b = _fresh_key()
    account_b, credential_b = asyncio.run(
        _connect_account(store, "user-two", "acct-b", master_b)
    )
    client, ec_key, _store = _client(store=store)
    response = _post(client, _token(ec_key, sub="user-one"), str(account_b))
    assert response.status_code == 404
    assert response.json() == {"error": "not_found"}
    meta = asyncio.run(store.list_metadata("user-two"))[0]
    assert meta.account_status is AccountStatus.CONNECTING
    row = store.credential_row(credential_b)
    assert row is not None
    assert row.status == "PENDING"
    assert row.wrapped_dek is not None


def test_unknown_and_malformed_ids_share_404() -> None:
    client, ec_key, _store = _client()
    token = _token(ec_key)
    unknown = _post(client, token, str(uuid4()))
    malformed = _post(client, token, "not-a-uuid")
    assert unknown.status_code == 404
    assert malformed.status_code == 404
    assert unknown.content == malformed.content
    assert unknown.json() == {"error": "not_found"}
    assert unknown.headers["cache-control"] == "no-store"


def test_disconnect_revokes_and_is_idempotent() -> None:
    store = InMemoryCredentialStore()
    agent_key, master = _fresh_key()
    account_id, credential_id = asyncio.run(
        _connect_account(store, "user-one", "acct-a", master)
    )
    client, ec_key, _store = _client(store=store, with_list=True)
    token = _token(ec_key)
    first = _post(client, token, str(account_id))
    assert first.status_code == 200
    assert first.json() == {"status": "disconnected"}
    assert first.headers["cache-control"] == "no-store"
    meta = asyncio.run(store.list_metadata("user-one"))[0]
    assert meta.account_status is AccountStatus.DISCONNECTED
    assert meta.credential_status == "REVOKED"
    row = store.credential_row(credential_id)
    assert row is not None
    assert row.status == "REVOKED"
    assert row.wrapped_dek is None
    listed = client.get("/v1/accounts", headers={"Authorization": f"Bearer {token}"})
    assert listed.status_code == 200
    assert listed.json() == {"accounts": []}
    second = _post(client, token, str(account_id))
    assert second.status_code == 200
    assert second.json() == {"status": "disconnected"}
    revoke_rows = [item for item in store.audit_rows() if item.action == "REVOKE"]
    assert len(revoke_rows) == 1
    assert revoke_rows[0].actor_kind == "USER"
    assert revoke_rows[0].actor_id == "user-one"
    blob = first.text + second.text + listed.text
    _secrets_hidden(blob, agent_key, master)
    assert "acct-a" not in blob


def test_disconnect_rate_limit_on_eleventh_call() -> None:
    client, ec_key, _store = _client()
    token = _token(ec_key)
    last = None
    for _ in range(10):
        last = _post(client, token, str(uuid4()))
        assert last is not None
        assert last.status_code == 404
    eleventh = _post(client, token, str(uuid4()))
    assert eleventh.status_code == 429
    assert eleventh.json() == {"error": "rate_limited"}
    assert eleventh.headers["retry-after"]
    assert eleventh.headers["cache-control"] == "no-store"


class _BusyDisconnector:
    async def disconnect(self, user_id: str, account_id: UUID) -> bool:
        del user_id, account_id
        raise DisconnectTemporary()


class _BoomDisconnector:
    async def disconnect(self, user_id: str, account_id: UUID) -> bool:
        raise RuntimeError("store exploded with secret-detail " + user_id + str(account_id))


class _BusyStore:
    async def list_metadata(self, user_id: str):
        del user_id
        raise CredentialStorageBusy()

    async def revoke(self, *args: object, **kwargs: object) -> None:
        del args, kwargs
        raise CredentialStorageBusy()


def test_temporary_and_internal_errors_hide_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    busy_client, ec_key, _store = _client(disconnector=_BusyDisconnector())
    busy = _post(busy_client, _token(ec_key), str(uuid4()))
    assert busy.status_code == 503
    assert busy.json() == {"error": "temporarily_unavailable"}
    assert busy.headers["cache-control"] == "no-store"
    assert "DisconnectTemporary" not in busy.text

    boom_client, ec_key2, _store2 = _client(disconnector=_BoomDisconnector())
    boom = _post(boom_client, _token(ec_key2), str(uuid4()))
    assert boom.status_code == 500
    assert boom.json() == {"error": "internal_error"}
    assert boom.headers["cache-control"] == "no-store"
    blob = caplog.text + busy.text + boom.text
    assert "store exploded" not in blob
    assert "secret-detail" not in blob
    assert "RuntimeError" not in blob


def test_store_busy_maps_to_503() -> None:
    disconnector = AccountDisconnector(_BusyStore(), lambda: _NOW * 1000)  # type: ignore[arg-type]
    client, ec_key, _store = _client(disconnector=disconnector)
    response = _post(client, _token(ec_key), str(uuid4()))
    assert response.status_code == 503
    assert response.json() == {"error": "temporarily_unavailable"}
    assert "credential storage busy" not in response.text
