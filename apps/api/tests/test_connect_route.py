"""Connect HTTP route. Fake JWKS, memory store, fake key service. No network."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from uuid import UUID, uuid4

import pytest
from eth_account import Account
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict
from tests.test_auth import _NOW, _claims, _Ec, _sign_es256
from tests.test_auth_wiring import _JWKS_URL, _Clock, _JwksState

from pluri_api.config import Settings
from pluri_api.credentials.connect_service import ConnectRequest, ConnectResult, ConnectService
from pluri_api.credentials.envelope import EnvelopeCipher
from pluri_api.credentials.fake_key_service import FakeKeyService, KeyServiceRole
from pluri_api.credentials.memory_store import InMemoryCredentialStore
from pluri_api.main import ConnectRouteConfigError, create_app

_ISSUER = "https://example.supabase.co/auth/v1"
_PHRASE = "one two three four five six seven eight nine ten eleven twelve"


def _fresh_key() -> tuple[str, str]:
    account = Account.create()
    key = "0x" + account.key.hex().removeprefix("0x")
    return key, account.address


def _settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "app_version": "0.1.0",
        "environment": "test",
        "pluri_supabase_issuer": _ISSUER,
        "pluri_supabase_jwks_url": _JWKS_URL,
        "pluri_connect_enabled": False,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def _service() -> tuple[ConnectService, InMemoryCredentialStore]:
    store = InMemoryCredentialStore()
    keys = FakeKeyService()
    cipher = EnvelopeCipher(keys.handle(KeyServiceRole.API))
    service = ConnectService(store, cipher, lambda: _NOW * 1000, uuid4)
    return service, store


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


def _body(**overrides: object) -> dict[str, object]:
    agent_key, _agent_address = _fresh_key()
    _master_key, master = _fresh_key()
    values: dict[str, object] = {
        "exchange_code": "hyperliquid",
        "environment": "testnet",
        "master_address": master,
        "agent_private_key": agent_key,
        "label": "desk",
    }
    values.update(overrides)
    return values


def _client(
    *,
    enabled: bool = True,
    service: object | None = None,
    clock: _Clock | None = None,
    environment: str = "test",
) -> tuple[TestClient, _Ec, InMemoryCredentialStore | None]:
    ec_key = _Ec()
    state = _JwksState({"keys": [ec_key.jwk]})
    store: InMemoryCredentialStore | None = None
    connect_service = service
    if enabled and service is None:
        built, store = _service()
        connect_service = built
    app = create_app(
        _settings(pluri_connect_enabled=enabled, environment=environment),
        jwks_transport=state.transport(),
        clock=clock or _Clock(),
        connect_service=connect_service,  # type: ignore[arg-type]
    )
    return TestClient(app), ec_key, store


def _post(
    client: TestClient,
    token: str | None,
    payload: dict[str, object] | None = None,
    **kwargs: object,
):
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    extra = kwargs.pop("headers", None)
    if isinstance(extra, dict):
        headers.update(extra)
    if payload is not None and "content" not in kwargs and "json" not in kwargs:
        kwargs["json"] = payload
    return client.post("/v1/accounts/connect", headers=headers, **kwargs)


def _secrets_hidden(blob: str, *values: str) -> None:
    for value in values:
        if value:
            assert value not in blob
        bare = value.removeprefix("0x")
        if len(bare) >= 16:
            assert bare not in blob


def test_route_absent_by_default_and_when_enabled_without_service() -> None:
    client, ec_key, _store = _client(enabled=False, service=None)
    missing = _post(client, _token(ec_key), _body())
    assert missing.status_code == 404

    enabled_only, ec_key2, _store2 = _client(enabled=True, service=None)
    # create_app with enabled True and no service must not mount the route.
    app = create_app(
        _settings(pluri_connect_enabled=True),
        jwks_transport=_JwksState({"keys": [ec_key2.jwk]}).transport(),
        clock=_Clock(),
    )
    response = TestClient(app).post("/v1/accounts/connect")
    assert response.status_code == 404
    del enabled_only


def test_production_refuses_to_start_when_connect_is_enabled() -> None:
    with pytest.raises(ConnectRouteConfigError) as caught:
        create_app(
            _settings(environment="production", pluri_connect_enabled=True),
            jwks_transport=_JwksState({"keys": []}).transport(),
        )
    text = f"{caught.value} {caught.value!r}"
    assert "production" not in text
    assert "true" not in text.lower()


def test_auth_gates(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    client, ec_key, _store = _client()
    payload = _body()
    missing = _post(client, None, payload)
    aal1 = _post(client, _token(ec_key, aal="aal1"), payload)
    stale = _post(
        client,
        _token(ec_key, amr=[{"method": "totp", "timestamp": _NOW - 400}]),
        payload,
    )
    assert missing.status_code == 401
    assert missing.json() == {"error": "unauthorized"}
    assert aal1.status_code == 403
    assert aal1.json() == {"error": "mfa_required"}
    assert stale.status_code == 403
    assert stale.json() == {"error": "recent_login_required"}
    blob = caplog.text + missing.text + aal1.text + stale.text
    _secrets_hidden(
        blob,
        str(payload["agent_private_key"]),
        str(payload["master_address"]),
    )


def test_fresh_aal2_connects(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    client, ec_key, store = _client()
    payload = _body()
    response = _post(client, _token(ec_key), payload)
    assert response.status_code == 201
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert set(body) == {"account_id", "credential_id", "fingerprint", "status"}
    assert body["status"] == "PENDING"
    assert len(body["fingerprint"]) == 8
    UUID(body["account_id"])
    UUID(body["credential_id"])
    assert store is not None
    blob = caplog.text + response.text
    _secrets_hidden(blob, str(payload["agent_private_key"]), str(payload["master_address"]))


@pytest.mark.parametrize(
    "kind",
    ["not_json", "wrong_type", "too_large", "lying_length", "streamed"],
)
def test_body_shape_refusals(kind: str, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    client, ec_key, _store = _client()
    token = _token(ec_key)
    payload = _body()
    key = str(payload["agent_private_key"])
    address = str(payload["master_address"])
    if kind == "not_json":
        response = _post(client, token, content=b"not-json")
        assert response.status_code == 400
        assert response.json() == {"error": "key_not_accepted"}
    elif kind == "wrong_type":
        response = _post(
            client,
            token,
            content=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "text/plain"},
        )
        assert response.status_code == 415
        assert response.json() == {"error": "unsupported_media_type"}
    elif kind == "too_large":
        huge = b'{"pad":"' + (b"a" * 4100) + b'"}'
        response = _post(client, token, content=huge)
        assert response.status_code == 413
        assert response.json() == {"error": "too_large"}
    elif kind == "lying_length":
        huge = b'{"pad":"' + (b"a" * 4100) + b'"}'
        response = _post(
            client,
            token,
            content=huge,
            headers={"Content-Length": "10"},
        )
        assert response.status_code == 413
        assert response.json() == {"error": "too_large"}
    else:
        def chunks() -> Iterator[bytes]:
            yield b'{"pad":"'
            yield b"a" * 3000
            yield b"b" * 3000
            yield b'"}'

        response = _post(client, token, content=chunks())
        assert response.status_code == 413
        assert response.json() == {"error": "too_large"}
    assert response.headers["cache-control"] == "no-store"
    blob = caplog.text + response.text
    _secrets_hidden(blob, key, address, _PHRASE)


@pytest.mark.parametrize(
    "body",
    [
        b"[" * 4000,
        b'{"a":' * 600 + b"1" + b"}" * 600,
    ],
)
def test_deeply_nested_json_is_refused(
    body: bytes, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    client, ec_key, _store = _client()
    assert len(body) <= 4096
    response = _post(client, _token(ec_key), content=body)
    assert response.status_code == 400
    assert response.json() == {"error": "key_not_accepted"}
    assert response.headers["cache-control"] == "no-store"
    assert "RecursionError" not in caplog.text + response.text


@pytest.mark.parametrize(
    "overrides",
    [
        {"extra": "nope"},
        {"agent_private_key": _PHRASE},
        {"environment": "mainnet"},
    ],
)
def test_invalid_connect_bodies(
    overrides: dict[str, object], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    client, ec_key, store = _client()
    payload = _body(**overrides)
    key = str(payload["agent_private_key"])
    address = str(payload["master_address"])
    response = _post(client, _token(ec_key), payload)
    assert response.status_code == 400
    assert response.json() == {"error": "key_not_accepted"}
    assert response.headers["cache-control"] == "no-store"
    assert store is not None
    blob = caplog.text + response.text
    _secrets_hidden(blob, key, address, _PHRASE)


def test_main_wallet_key_is_refused(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    client, ec_key, _store = _client()
    agent_key, master = _fresh_key()
    payload = _body(agent_private_key=agent_key, master_address=master)
    response = _post(client, _token(ec_key), payload)
    assert response.status_code == 400
    assert response.json() == {"error": "key_not_accepted"}
    blob = caplog.text + response.text
    _secrets_hidden(blob, agent_key, master)


def test_account_unavailable_matches_invalid_request_bytes() -> None:
    client, ec_key, _store = _client()
    payload = _body()
    first = _post(client, _token(ec_key), payload)
    assert first.status_code == 201
    other_key, _other = _fresh_key()
    taken = dict(payload)
    taken["agent_private_key"] = other_key
    unavailable = _post(client, _token(ec_key, sub="user-two"), taken)
    wallet_key, wallet_address = _fresh_key()
    invalid = _post(
        client,
        _token(ec_key, sub="user-three"),
        _body(agent_private_key=wallet_key, master_address=wallet_address),
    )
    assert unavailable.status_code == 400
    assert invalid.status_code == 400
    assert unavailable.content == invalid.content
    assert unavailable.json() == {"error": "key_not_accepted"}


def test_rate_limit_user_failures_other_user_and_window(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    clock = _Clock()
    client, ec_key, _store = _client(clock=clock)
    token = _token(ec_key)
    last = None
    for _ in range(5):
        last = _post(client, token, _body(agent_private_key=_PHRASE))
        assert last is not None
        assert last.status_code == 400
    sixth = _post(client, token, _body())
    assert sixth.status_code == 429
    assert sixth.json() == {"error": "rate_limited"}
    assert sixth.headers["retry-after"]
    assert sixth.headers["cache-control"] == "no-store"

    other = _post(client, _token(ec_key, sub="user-two"), _body())
    assert other.status_code == 201

    clock.now_s += 601
    later = _post(
        client,
        _token(
            ec_key,
            exp=clock.now_s + 60,
            iat=clock.now_s - 10,
            amr=[{"method": "totp", "timestamp": clock.now_s - 10}],
        ),
        _body(),
    )
    assert later.status_code == 201
    blob = caplog.text + sixth.text + other.text + later.text
    assert _PHRASE not in blob


def test_rate_limit_address() -> None:
    client, ec_key, _store = _client()
    last_ok = None
    for index in range(20):
        last_ok = _post(
            client,
            _token(ec_key, sub=f"user-{index}"),
            _body(agent_private_key=_PHRASE),
        )
        assert last_ok.status_code == 400
    limited = _post(client, _token(ec_key, sub="user-last"), _body())
    assert limited.status_code == 429
    assert limited.json() == {"error": "rate_limited"}
    assert limited.headers["retry-after"]


class _BoomService:
    async def connect(self, user_id: str, request: ConnectRequest) -> ConnectResult:
        key = request.agent_private_key.get_secret_value()
        raise RuntimeError(key + user_id)


def test_unexpected_service_error_hides_the_key(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    client, ec_key, _store = _client(service=_BoomService())
    payload = _body()
    response = _post(client, _token(ec_key), payload)
    assert response.status_code == 500
    assert response.json() == {"error": "internal_error"}
    assert response.headers["cache-control"] == "no-store"
    blob = caplog.text + response.text
    _secrets_hidden(blob, str(payload["agent_private_key"]), str(payload["master_address"]))
    assert "RuntimeError" not in blob
    assert "user-one" not in blob


class _ValidateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    secret: str


def test_global_validation_handler_hides_input(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    client, _ec_key, _store = _client(enabled=False)
    app = client.app

    @app.post("/test-validate")
    def _validate(body: _ValidateBody) -> dict[str, str]:
        del body
        return {"ok": "1"}

    payload = _body()
    key = str(payload["agent_private_key"])
    address = str(payload["master_address"])
    response = client.post("/test-validate", json={"secret": key, "extra": address})
    assert response.status_code == 422
    assert response.json() == {"error": "invalid_request"}
    blob = caplog.text + response.text
    _secrets_hidden(blob, key, address)
    assert "extra" not in response.text


class _RecordingService:
    def __init__(self) -> None:
        self.user_ids: list[str] = []
        self.inner, self.store = _service()

    async def connect(self, user_id: str, request: ConnectRequest) -> ConnectResult:
        self.user_ids.append(user_id)
        return await self.inner.connect(user_id, request)


def test_body_user_id_cannot_change_owner() -> None:
    recorder = _RecordingService()
    client, ec_key, _store = _client(service=recorder)
    payload = _body()
    payload["user_id"] = "attacker"
    refused = _post(client, _token(ec_key), payload)
    assert refused.status_code == 400
    assert refused.json() == {"error": "key_not_accepted"}
    assert recorder.user_ids == []

    clean = _body()
    ok = _post(client, _token(ec_key), clean)
    assert ok.status_code == 201
    assert recorder.user_ids == ["user-one"]
