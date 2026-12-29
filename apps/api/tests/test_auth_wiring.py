"""Wired API login checks. JWKS download is faked. No network."""

from __future__ import annotations

import hashlib
import hmac
import threading

import httpx
import pytest
from fastapi.testclient import TestClient
from tests.test_auth import (
    _ISSUER,
    _NOW,
    _b64url,
    _b64url_json,
    _claims,
    _Ec,
    _sign_es256,
)

from pluri_api.auth.jwks import JwksSource
from pluri_api.auth.settings import AuthSettingsError
from pluri_api.config import Settings
from pluri_api.main import create_app

_JWKS_URL = "https://example.supabase.co/auth/v1/.well-known/jwks.json"


class _Clock:
    def __init__(self, now_s: int = _NOW) -> None:
        self.now_s = now_s

    def __call__(self) -> int:
        return self.now_s


class _JwksState:
    def __init__(self, body: dict[str, object], status: int = 200) -> None:
        self.body = body
        self.status = status
        self.calls = 0

    def transport(self) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            del request
            self.calls += 1
            if self.status != 200:
                return httpx.Response(self.status, text="no")
            return httpx.Response(200, json=self.body)

        return httpx.MockTransport(handler)


def _settings(**overrides: str) -> Settings:
    values: dict[str, str] = {
        "app_version": "0.1.0",
        "pluri_supabase_issuer": _ISSUER,
        "pluri_supabase_jwks_url": _JWKS_URL,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def _client(
    state: _JwksState,
    clock: _Clock | None = None,
) -> TestClient:
    app = create_app(
        _settings(),
        jwks_transport=state.transport(),
        clock=clock or _Clock(),
    )
    return TestClient(app)


def _es_token(ec_key: _Ec, **claim_overrides: object) -> str:
    return _sign_es256(
        ec_key.private,
        {"alg": "ES256", "kid": "ec-1", "typ": "JWT"},
        _claims(**claim_overrides),
    )


def test_valid_es256_token_is_accepted() -> None:
    ec_key = _Ec()
    state = _JwksState({"keys": [ec_key.jwk]})
    token = _es_token(ec_key, aal="aal2")
    response = _client(state).get(
        "/v1/session",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 200
    assert response.json() == {"aal": "aal2"}
    assert set(response.json()) == {"aal"}


@pytest.mark.parametrize(
    "token_factory",
    [
        lambda key: _es_token(key, aal="aal2", exp=_NOW - 31),
        lambda key: _es_token(key, aal="aal2", iss="https://other.example/auth/v1"),
        lambda key: _es_token(key, aal="aal2", aud="anon"),
    ],
)
def test_bad_claims_are_refused(token_factory) -> None:
    ec_key = _Ec()
    state = _JwksState({"keys": [ec_key.jwk]})
    response = _client(state).get(
        "/v1/session",
        headers={"Authorization": f"Bearer {token_factory(ec_key)}"},
    )
    assert response.status_code == 401
    assert response.json() == {"error": "unauthorized"}


def test_wrong_signature_hs256_and_none_are_refused() -> None:
    ec_key = _Ec()
    state = _JwksState({"keys": [ec_key.jwk]})
    client = _client(state)
    good = _es_token(ec_key, aal="aal2")
    head, body, _sig = good.split(".")
    bad_sig = client.get(
        "/v1/session",
        headers={"Authorization": f"Bearer {head}.{body}.{_b64url(b'\x00' * 64)}"},
    )
    none_token = (
        _b64url_json({"alg": "none", "kid": "ec-1"})
        + "."
        + _b64url_json(_claims(aal="aal2"))
        + "."
    )
    none = client.get("/v1/session", headers={"Authorization": f"Bearer {none_token}"})
    pem_head = _b64url_json({"alg": "HS256", "kid": "ec-1"})
    pem_body = _b64url_json(_claims(aal="aal2"))
    digest = hmac.new(b"secret", f"{pem_head}.{pem_body}".encode("ascii"), hashlib.sha256)
    hs_token = f"{pem_head}.{pem_body}.{_b64url(digest.digest())}"
    hs = client.get("/v1/session", headers={"Authorization": f"Bearer {hs_token}"})
    assert bad_sig.status_code == 401
    assert none.status_code == 401
    assert hs.status_code == 401
    assert bad_sig.json() == {"error": "unauthorized"}


def test_unknown_kid_refreshes_once_then_refuses() -> None:
    ec_key = _Ec()
    state = _JwksState({"keys": [ec_key.jwk]})
    clock = _Clock()
    source = JwksSource(_JWKS_URL, clock=clock, transport=state.transport())
    source.keys_for("ec-1")
    assert state.calls == 1
    source.keys_for("missing")
    assert state.calls == 2
    assert source.keys_for("missing").get("missing") is None


def test_unknown_kid_refresh_is_rate_limited() -> None:
    ec_key = _Ec()
    state = _JwksState({"keys": [ec_key.jwk]})
    clock = _Clock()
    source = JwksSource(_JWKS_URL, clock=clock, transport=state.transport())
    source.keys_for("ec-1")
    source.keys_for("missing-one")
    assert state.calls == 2
    clock.now_s += 30
    source.keys_for("missing-two")
    assert state.calls == 2


def test_download_failure_keeps_fresh_enough_cache() -> None:
    ec_key = _Ec()
    state = _JwksState({"keys": [ec_key.jwk]})
    clock = _Clock()
    source = JwksSource(_JWKS_URL, clock=clock, transport=state.transport())
    first = source.keys_for("ec-1")
    assert first.get("ec-1") is not None
    state.status = 500
    clock.now_s += 700
    kept = source.keys_for("ec-1")
    assert kept.get("ec-1") is not None


def test_download_failure_without_usable_cache_fails_closed() -> None:
    state = _JwksState({"keys": []}, status=500)
    clock = _Clock()
    source = JwksSource(_JWKS_URL, clock=clock, transport=state.transport())
    with pytest.raises(RuntimeError, match="jwks unavailable"):
        source.keys_for("ec-1")

    ec_key = _Ec()
    ok = _JwksState({"keys": [ec_key.jwk]})
    source = JwksSource(_JWKS_URL, clock=clock, transport=ok.transport())
    source.keys_for("ec-1")
    ok.status = 500
    clock.now_s += 3600
    with pytest.raises(RuntimeError, match="jwks unavailable"):
        source.keys_for("ec-1")


def test_symmetric_jwk_does_not_allow_hs256() -> None:
    ec_key = _Ec()
    oct_key = {
        "kty": "oct",
        "kid": "sym-1",
        "alg": "HS256",
        "k": _b64url(b"not-a-real-hmac-secret-value"),
    }
    state = _JwksState({"keys": [ec_key.jwk, oct_key]})
    head = _b64url_json({"alg": "HS256", "kid": "sym-1"})
    body = _b64url_json(_claims(aal="aal2"))
    digest = hmac.new(
        b"not-a-real-hmac-secret-value",
        f"{head}.{body}".encode("ascii"),
        hashlib.sha256,
    ).digest()
    token = f"{head}.{body}.{_b64url(digest)}"
    response = _client(state).get(
        "/v1/session",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 401
    good = _client(state).get(
        "/v1/session",
        headers={"Authorization": f"Bearer {_es_token(ec_key, aal='aal2')}"},
    )
    assert good.status_code == 200


def test_startup_refuses_missing_or_http_settings() -> None:
    with pytest.raises(AuthSettingsError, match="https"):
        create_app(
            Settings(
                _env_file=None,
                pluri_supabase_issuer="",
                pluri_supabase_jwks_url=_JWKS_URL,
            )
        )
    leaked = "http://example.supabase.co/auth/v1"
    with pytest.raises(AuthSettingsError) as caught:
        create_app(
            Settings(
                _env_file=None,
                pluri_supabase_issuer=leaked,
                pluri_supabase_jwks_url=_JWKS_URL,
            )
        )
    text = f"{caught.value} {caught.value!r}"
    assert leaked not in text
    assert "http://" not in text


def test_session_route_status_codes() -> None:
    ec_key = _Ec()
    state = _JwksState({"keys": [ec_key.jwk]})
    client = _client(state)
    missing = client.get("/v1/session")
    aal1 = client.get(
        "/v1/session",
        headers={"Authorization": f"Bearer {_es_token(ec_key)}"},
    )
    aal2 = client.get(
        "/v1/session",
        headers={"Authorization": f"Bearer {_es_token(ec_key, aal='aal2')}"},
    )
    assert missing.status_code == 401
    assert missing.json() == {"error": "unauthorized"}
    assert aal1.status_code == 403
    assert aal1.json() == {"error": "mfa_required"}
    assert aal2.status_code == 200
    assert aal2.json() == {"aal": "aal2"}
    blob = missing.text + aal1.text + aal2.text
    assert "user-one" not in blob
    assert "@" not in blob


def test_two_threads_share_one_download() -> None:
    ec_key = _Ec()
    state = _JwksState({"keys": [ec_key.jwk]})
    started = threading.Barrier(2)
    release = threading.Event()

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        state.calls += 1
        release.wait(timeout=2)
        return httpx.Response(200, json=state.body)

    source = JwksSource(
        _JWKS_URL,
        clock=_Clock(),
        transport=httpx.MockTransport(handler),
    )
    results: list[object] = []

    def worker() -> None:
        started.wait(timeout=2)
        results.append(source.keys_for("ec-1"))

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    release.set()
    for thread in threads:
        thread.join(timeout=3)
    assert state.calls == 1
    assert len(results) == 2
    assert results[0] is results[1]
    assert results[0].get("ec-1") is not None  # type: ignore[union-attr]


def test_failed_download_backs_off_for_30_seconds() -> None:
    ec_key = _Ec()
    state = _JwksState({"keys": [ec_key.jwk]})
    clock = _Clock()
    source = JwksSource(_JWKS_URL, clock=clock, transport=state.transport())
    source.keys_for("ec-1")
    assert state.calls == 1
    state.status = 500
    clock.now_s += 700
    kept = source.keys_for("ec-1")
    assert kept.get("ec-1") is not None
    assert state.calls == 2
    for _ in range(10):
        clock.now_s += 2
        again = source.keys_for("ec-1")
        assert again.get("ec-1") is not None
    assert state.calls == 2
    clock.now_s += 10
    source.keys_for("ec-1")
    assert state.calls == 3


def test_hour_of_failed_downloads_fails_closed() -> None:
    ec_key = _Ec()
    state = _JwksState({"keys": [ec_key.jwk]})
    clock = _Clock()
    source = JwksSource(_JWKS_URL, clock=clock, transport=state.transport())
    source.keys_for("ec-1")
    state.status = 500
    clock.now_s += 3600
    with pytest.raises(RuntimeError, match="jwks unavailable"):
        source.keys_for("ec-1")


def test_empty_key_list_keeps_previous_keys() -> None:
    ec_key = _Ec()
    state = _JwksState({"keys": [ec_key.jwk]})
    clock = _Clock()
    source = JwksSource(_JWKS_URL, clock=clock, transport=state.transport())
    source.keys_for("ec-1")
    state.body = {"keys": []}
    clock.now_s += 700
    kept = source.keys_for("ec-1")
    assert kept.get("ec-1") is not None


def test_empty_key_list_with_no_cache_raises() -> None:
    state = _JwksState({"keys": []})
    source = JwksSource(_JWKS_URL, clock=_Clock(), transport=state.transport())
    with pytest.raises(RuntimeError, match="jwks unavailable"):
        source.keys_for("ec-1")


def test_success_after_failure_works_again() -> None:
    ec_key = _Ec()
    state = _JwksState({"keys": [ec_key.jwk]})
    clock = _Clock()
    source = JwksSource(_JWKS_URL, clock=clock, transport=state.transport())
    source.keys_for("ec-1")
    state.status = 500
    clock.now_s += 700
    source.keys_for("ec-1")
    state.status = 200
    clock.now_s += 30
    restored = source.keys_for("ec-1")
    assert restored.get("ec-1") is not None
    assert state.calls == 3

