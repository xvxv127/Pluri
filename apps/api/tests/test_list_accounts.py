"""Read-only accounts list route. Fake JWKS, memory store. No network."""

from __future__ import annotations

import asyncio
import os
from uuid import UUID, uuid4

from eth_account import Account
from fastapi.testclient import TestClient
from tests.test_auth import _NOW, _claims, _Ec, _sign_es256
from tests.test_auth_wiring import _JWKS_URL, _Clock, _JwksState

from pluri_api.config import Settings
from pluri_api.credentials.envelope import SealedSecret
from pluri_api.credentials.memory_store import InMemoryCredentialStore
from pluri_api.credentials.store import CredentialMetadata
from pluri_api.domain.enums import AccountStatus, ExchangeEnvironment
from pluri_api.main import create_app

_ISSUER = "https://example.supabase.co/auth/v1"
_FIELDS = {
    "account_id",
    "label",
    "exchange_code",
    "environment",
    "account_status",
    "credential_status",
    "fingerprint",
    "agent_valid_until_ms",
}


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


def _client(reader: object | None = None) -> tuple[TestClient, _Ec]:
    ec_key = _Ec()
    state = _JwksState({"keys": [ec_key.jwk]})
    app = create_app(
        _settings(),
        jwks_transport=state.transport(),
        clock=_Clock(),
        account_list_reader=reader,  # type: ignore[arg-type]
    )
    return TestClient(app), ec_key


def _get(client: TestClient, token: str | None):
    headers = {}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return client.get("/v1/accounts", headers=headers)


async def _connect_account(
    store: InMemoryCredentialStore,
    user_id: str,
    account_ref: str,
    master_address: str,
    label: str | None,
) -> UUID:
    account_id = await store.create_account(
        user_id,
        account_ref,
        "hyperliquid",
        master_address,
        ExchangeEnvironment.TESTNET,
        label,
        _NOW * 1000,
    )
    await store.put(
        user_id,
        account_id,
        uuid4(),
        _sealed(),
        "hyperliquid.agent.v1",
        _NOW * 1000,
    )
    return account_id


class _FailingReader:
    async def list_metadata(self, user_id: str) -> list[CredentialMetadata]:
        del user_id
        raise RuntimeError("store exploded with secret-detail")


class _StaticReader:
    def __init__(self, rows: list[CredentialMetadata]) -> None:
        self._rows = rows

    async def list_metadata(self, user_id: str) -> list[CredentialMetadata]:
        del user_id
        return list(self._rows)


def _meta(
    *,
    label: str | None,
    status: AccountStatus = AccountStatus.CONNECTING,
    account_id: UUID | None = None,
) -> CredentialMetadata:
    return CredentialMetadata(
        account_id=account_id or uuid4(),
        account_ref="hidden-ref",
        exchange_code="hyperliquid",
        environment=ExchangeEnvironment.TESTNET,
        account_status=status,
        label=label,
        credential_id=uuid4(),
        credential_status="PENDING",
        fingerprint="abcd1234",
        agent_valid_until_ms=None,
    )


def test_list_route_absent_without_reader() -> None:
    client, ec_key = _client()
    response = _get(client, _token(ec_key))
    assert response.status_code == 404


def test_list_needs_login_like_session() -> None:
    client, ec_key = _client(_StaticReader([]))
    missing = _get(client, None)
    aal1 = _get(client, _token(ec_key, aal="aal1"))
    assert missing.status_code == 401
    assert missing.json() == {"error": "unauthorized"}
    assert aal1.status_code == 403
    assert aal1.json() == {"error": "mfa_required"}


def test_user_a_never_sees_user_b_accounts() -> None:
    store = InMemoryCredentialStore()
    _agent_key, master_a = _fresh_key()
    _agent_b, master_b = _fresh_key()
    asyncio.run(_connect_account(store, "user-one", "acct-a", master_a, "alpha"))
    asyncio.run(_connect_account(store, "user-two", "acct-b", master_b, "beta"))
    client, ec_key = _client(store)
    response = _get(client, _token(ec_key, sub="user-one"))
    assert response.status_code == 200
    labels = [item["label"] for item in response.json()["accounts"]]
    assert labels == ["alpha"]
    assert "beta" not in response.text
    assert "acct-b" not in response.text


def test_item_fields_are_exact_allowlist() -> None:
    store = InMemoryCredentialStore()
    _agent_key, master = _fresh_key()
    asyncio.run(_connect_account(store, "user-one", "acct-a", master, "desk"))
    client, ec_key = _client(store)
    response = _get(client, _token(ec_key))
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    accounts = response.json()["accounts"]
    assert len(accounts) == 1
    assert set(accounts[0]) == _FIELDS
    assert accounts[0]["environment"] == "TESTNET"
    assert accounts[0]["account_status"] == "CONNECTING"


def test_disconnected_accounts_are_hidden() -> None:
    store = InMemoryCredentialStore()
    _agent_key, master = _fresh_key()
    asyncio.run(
        store.create_account(
            "user-one",
            "acct-dead",
            "hyperliquid",
            master,
            ExchangeEnvironment.TESTNET,
            "gone",
            _NOW * 1000,
        )
    )
    asyncio.run(_connect_account(store, "user-one", "acct-live", master, "live"))
    client, ec_key = _client(store)
    response = _get(client, _token(ec_key))
    labels = [item["label"] for item in response.json()["accounts"]]
    assert labels == ["live"]
    assert "gone" not in response.text


def test_list_orders_by_label_then_account_id() -> None:
    same_high = UUID("00000000-0000-4000-8000-000000000002")
    same_low = UUID("00000000-0000-4000-8000-000000000001")
    rows = [
        _meta(label=None, account_id=UUID("00000000-0000-4000-8000-000000000003")),
        _meta(label="Beta", account_id=UUID("00000000-0000-4000-8000-000000000004")),
        _meta(label="alpha", account_id=UUID("00000000-0000-4000-8000-000000000005")),
        _meta(label="Same", account_id=same_high),
        _meta(label="same", account_id=same_low),
        _meta(label="hidden", status=AccountStatus.DISCONNECTED),
    ]
    client, ec_key = _client(_StaticReader(rows))
    response = _get(client, _token(ec_key))
    accounts = response.json()["accounts"]
    assert [item["label"] for item in accounts] == [
        "alpha",
        "Beta",
        "same",
        "Same",
        None,
    ]
    assert accounts[2]["account_id"] == str(same_low)
    assert accounts[3]["account_id"] == str(same_high)


def test_list_caps_at_100() -> None:
    rows = [_meta(label=f"n{index:03d}") for index in range(101)]
    client, ec_key = _client(_StaticReader(rows))
    response = _get(client, _token(ec_key))
    accounts = response.json()["accounts"]
    assert len(accounts) == 100
    assert accounts[0]["label"] == "n000"
    assert accounts[-1]["label"] == "n099"


def test_reader_failure_is_fixed_503() -> None:
    client, ec_key = _client(_FailingReader())
    response = _get(client, _token(ec_key))
    assert response.status_code == 503
    assert response.json() == {"error": "temporarily_unavailable"}
    assert response.headers["cache-control"] == "no-store"
    assert "store exploded" not in response.text
    assert "secret-detail" not in response.text
    assert "RuntimeError" not in response.text


def test_list_body_hides_key_address_and_account_ref() -> None:
    store = InMemoryCredentialStore()
    agent_key, master = _fresh_key()
    account_ref = "acct-secret-ref"
    asyncio.run(_connect_account(store, "user-one", account_ref, master, "desk"))
    client, ec_key = _client(store)
    response = _get(client, _token(ec_key))
    assert response.status_code == 200
    blob = response.text
    assert agent_key not in blob
    assert master not in blob
    assert account_ref not in blob
    assert "hidden-ref" not in blob
    assert "credential_id" not in blob
    assert "account_ref" not in blob
