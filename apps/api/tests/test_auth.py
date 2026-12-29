"""Access-token verification library. Keys and tokens are built in memory."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from pluri_api.auth.guards import (
    build_auth_dependencies,
    install_auth_handlers,
    require_aal2,
    require_recent_login,
    require_sensitive,
)
from pluri_api.auth.keys import JwkSet
from pluri_api.auth.models import (
    AuthenticatedUser,
    AuthFailed,
    InsufficientAssurance,
    RecentLoginRequired,
)
from pluri_api.auth.verify import verify_access_token

_ISSUER = "https://example.supabase.co/auth/v1"
_AUDIENCE = "authenticated"
_NOW = 1_800_000_000
_USER = "user-one"
_SOURCE_FILES = (
    Path(__file__).resolve().parents[1] / "src" / "pluri_api" / "auth" / "__init__.py",
    Path(__file__).resolve().parents[1] / "src" / "pluri_api" / "auth" / "models.py",
    Path(__file__).resolve().parents[1] / "src" / "pluri_api" / "auth" / "keys.py",
    Path(__file__).resolve().parents[1] / "src" / "pluri_api" / "auth" / "verify.py",
    Path(__file__).resolve().parents[1] / "src" / "pluri_api" / "auth" / "guards.py",
    Path(__file__).resolve().parents[1] / "src" / "pluri_api" / "auth" / "jwks.py",
    Path(__file__).resolve().parents[1] / "src" / "pluri_api" / "auth" / "settings.py",
)


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_json(payload: dict[str, object] | str) -> str:
    if isinstance(payload, str):
        return _b64url(payload.encode("utf-8"))
    return _b64url(json.dumps(payload, separators=(",", ":")).encode("utf-8"))


class _Ec:
    def __init__(self) -> None:
        self.private = ec.generate_private_key(ec.SECP256R1())
        self.public = self.private.public_key()
        numbers = self.public.public_numbers()
        self.jwk = {
            "kty": "EC",
            "crv": "P-256",
            "kid": "ec-1",
            "alg": "ES256",
            "x": _b64url(numbers.x.to_bytes(32, "big")),
            "y": _b64url(numbers.y.to_bytes(32, "big")),
        }


class _Rsa:
    def __init__(self, bits: int = 2048) -> None:
        self.private = rsa.generate_private_key(public_exponent=65537, key_size=bits)
        self.public = self.private.public_key()
        numbers = self.public.public_numbers()
        size = (numbers.n.bit_length() + 7) // 8
        self.jwk = {
            "kty": "RSA",
            "kid": "rsa-1",
            "alg": "RS256",
            "n": _b64url(numbers.n.to_bytes(size, "big")),
            "e": _b64url(numbers.e.to_bytes((numbers.e.bit_length() + 7) // 8, "big")),
        }


def _claims(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "sub": _USER,
        "exp": _NOW + 60,
        "iat": _NOW - 10,
        "iss": _ISSUER,
        "aud": _AUDIENCE,
        "role": "authenticated",
    }
    payload.update(overrides)
    return payload


def _sign_es256(
    private: ec.EllipticCurvePrivateKey,
    header: dict[str, object],
    payload: object,
) -> str:
    head = _b64url_json(header)
    body = payload if isinstance(payload, str) else _b64url_json(payload)
    der = private.sign(f"{head}.{body}".encode("ascii"), ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der)
    sig = _b64url(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
    return f"{head}.{body}.{sig}"


def _sign_rs256(private: rsa.RSAPrivateKey, header: dict[str, object], payload: object) -> str:
    head = _b64url_json(header)
    body = payload if isinstance(payload, str) else _b64url_json(payload)
    sig = private.sign(
        f"{head}.{body}".encode("ascii"),
        padding.PKCS1v15(),
        hashes.SHA256(),
    )
    return f"{head}.{body}.{_b64url(sig)}"


def _keys(*jwks: dict[str, object]) -> JwkSet:
    return JwkSet.from_json({"keys": list(jwks)})


def _verify(token: str, keys: JwkSet) -> AuthenticatedUser:
    return verify_access_token(
        token,
        keys,
        issuer=_ISSUER,
        audience=_AUDIENCE,
        now_s=_NOW,
    )


def test_valid_es256_and_rs256_tokens() -> None:
    ec_key = _Ec()
    rsa_key = _Rsa()
    keys = _keys(ec_key.jwk, rsa_key.jwk)
    es_token = _sign_es256(
        ec_key.private,
        {"alg": "ES256", "kid": "ec-1", "typ": "JWT"},
        _claims(
            aal="aal2",
            session_id="sess-1",
            amr=[
                {"method": "password", "timestamp": 10},
                "bad",
                {"method": "totp", "timestamp": 40},
                {"timestamp": "nope"},
            ],
        ),
    )
    user = _verify(es_token, keys)
    assert user.user_id == _USER
    assert user.aal == "aal2"
    assert user.session_id == "sess-1"
    assert user.last_auth_s == 40
    rs_token = _sign_rs256(
        rsa_key.private,
        {"alg": "RS256", "kid": "rsa-1"},
        _claims(),
    )
    plain = _verify(rs_token, keys)
    assert plain.aal == "aal1"
    assert plain.last_auth_s is None
    assert "token" not in repr(user)
    assert _USER not in repr(user)


@pytest.mark.parametrize(
    "overrides",
    [
        {"exp": _NOW - 31},
        {"iat": _NOW + 31},
        {"nbf": _NOW + 31},
        {"iss": "https://other.example/auth/v1"},
        {"aud": "anon"},
        {"role": "anon"},
        {"role": "service_role"},
        {"sub": ""},
        {"sub": "x" * 129},
        {"exp": True},
        {"exp": 1.5},
        {"aal": "aal3"},
    ],
)
def test_refused_claims(overrides: dict[str, object]) -> None:
    ec_key = _Ec()
    token = _sign_es256(ec_key.private, {"alg": "ES256", "kid": "ec-1"}, _claims(**overrides))
    with pytest.raises(AuthFailed):
        _verify(token, _keys(ec_key.jwk))


def test_missing_required_claims_are_refused() -> None:
    ec_key = _Ec()
    keys = _keys(ec_key.jwk)
    for missing in ("sub", "exp", "iat"):
        payload = _claims()
        del payload[missing]
        token = _sign_es256(ec_key.private, {"alg": "ES256", "kid": "ec-1"}, payload)
        with pytest.raises(AuthFailed):
            _verify(token, keys)


def test_leeway_and_list_audience_are_accepted() -> None:
    ec_key = _Ec()
    keys = _keys(ec_key.jwk)
    inside = _sign_es256(
        ec_key.private,
        {"alg": "ES256", "kid": "ec-1"},
        _claims(exp=_NOW - 10),
    )
    assert _verify(inside, keys).expires_at_s == _NOW - 10
    listed = _sign_es256(
        ec_key.private,
        {"alg": "ES256", "kid": "ec-1"},
        _claims(aud=["other", _AUDIENCE]),
    )
    assert _verify(listed, keys).user_id == _USER


def test_algorithm_and_header_attacks_are_refused() -> None:
    ec_key = _Ec()
    rsa_key = _Rsa()
    keys = _keys(ec_key.jwk, rsa_key.jwk)
    none_token = (
        _b64url_json({"alg": "none", "kid": "ec-1"})
        + "."
        + _b64url_json(_claims())
        + "."
    )
    with pytest.raises(AuthFailed):
        _verify(none_token, keys)

    pem = ec_key.public.public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
    head = _b64url_json({"alg": "HS256", "kid": "ec-1"})
    body = _b64url_json(_claims())
    digest = hmac.new(pem, f"{head}.{body}".encode("ascii"), hashlib.sha256).digest()
    with pytest.raises(AuthFailed):
        _verify(f"{head}.{body}.{_b64url(digest)}", keys)

    mixed_ec = _sign_es256(ec_key.private, {"alg": "ES256", "kid": "rsa-1"}, _claims())
    mixed_rsa = _sign_rs256(rsa_key.private, {"alg": "RS256", "kid": "ec-1"}, _claims())
    with pytest.raises(AuthFailed):
        _verify(mixed_ec, keys)
    with pytest.raises(AuthFailed):
        _verify(mixed_rsa, keys)

    unknown = _sign_es256(ec_key.private, {"alg": "ES256", "kid": "missing"}, _claims())
    no_kid = _sign_es256(ec_key.private, {"alg": "ES256"}, _claims())
    with pytest.raises(AuthFailed):
        _verify(unknown, keys)
    with pytest.raises(AuthFailed):
        _verify(no_kid, keys)

    for extra in ("crit", "jku", "x5u", "jwk", "x5c"):
        header = {"alg": "ES256", "kid": "ec-1", extra: []}
        token = _sign_es256(ec_key.private, header, _claims())
        with pytest.raises(AuthFailed):
            _verify(token, keys)

    good = _sign_es256(ec_key.private, {"alg": "ES256", "kid": "ec-1"}, _claims())
    head, body, sig = good.split(".")
    tampered_payload = _b64url_json(_claims(sub="user-two"))
    with pytest.raises(AuthFailed):
        _verify(f"{head}.{tampered_payload}.{sig}", keys)
    bad_sig = _b64url(b"\x00" * 64)
    with pytest.raises(AuthFailed):
        _verify(f"{head}.{body}.{bad_sig}", keys)
    short_sig = _b64url(b"\x01" * 32)
    with pytest.raises(AuthFailed):
        _verify(f"{head}.{body}.{short_sig}", keys)
    with pytest.raises(AuthFailed):
        _verify(good[:-4], keys)
    with pytest.raises(AuthFailed):
        _verify(good + ".extra", keys)
    with pytest.raises(AuthFailed):
        _verify(f"{head}.{body}", keys)
    with pytest.raises(AuthFailed):
        _verify("", keys)
    with pytest.raises(AuthFailed):
        _verify("a" * 9000, keys)

    dup = (
        '{"sub":"user-one","sub":"user-two","exp":1800000060,'
        f'"iat":1799999990,"iss":"{_ISSUER}",'
        '"aud":"authenticated","role":"authenticated"}'
    )
    dup_token = _sign_es256(ec_key.private, {"alg": "ES256", "kid": "ec-1"}, dup)
    with pytest.raises(AuthFailed):
        _verify(dup_token, keys)
    nan = (
        '{"sub":"user-one","exp":NaN,"iat":1799999990,'
        f'"iss":"{_ISSUER}","aud":"authenticated","role":"authenticated"'
        "}"
    )
    nan_token = _sign_es256(ec_key.private, {"alg": "ES256", "kid": "ec-1"}, nan)
    with pytest.raises(AuthFailed):
        _verify(nan_token, keys)


def test_jwk_set_accepts_and_rejects() -> None:
    ec_key = _Ec()
    rsa_key = _Rsa()
    parsed = _keys(ec_key.jwk, rsa_key.jwk)
    assert parsed.get("ec-1") is not None
    assert parsed.get("rsa-1") is not None
    with pytest.raises(ValueError, match="jwk set is invalid"):
        JwkSet.from_json({"keys": [{"kty": "oct", "kid": "s", "k": "abc"}]})
    with pytest.raises(ValueError, match="jwk set is invalid"):
        JwkSet.from_json({"keys": [{"kty": "OKP", "kid": "o", "crv": "Ed25519", "x": "abc"}]})
    p384 = ec.generate_private_key(ec.SECP384R1()).public_key().public_numbers()
    with pytest.raises(ValueError, match="jwk set is invalid"):
        JwkSet.from_json(
            {
                "keys": [
                    {
                        "kty": "EC",
                        "crv": "P-384",
                        "kid": "p384",
                        "x": _b64url(p384.x.to_bytes(48, "big")),
                        "y": _b64url(p384.y.to_bytes(48, "big")),
                    }
                ]
            }
        )
    small = _Rsa(1024)
    with pytest.raises(ValueError, match="jwk set is invalid"):
        JwkSet.from_json({"keys": [small.jwk]})
    private_jwk = dict(ec_key.jwk)
    private_jwk["d"] = "abc"
    with pytest.raises(ValueError, match="jwk set is invalid"):
        JwkSet.from_json({"keys": [private_jwk]})
    with pytest.raises(ValueError, match="jwk set is invalid"):
        JwkSet.from_json({"keys": [ec_key.jwk, dict(ec_key.jwk)]})
    missing = dict(ec_key.jwk)
    del missing["kid"]
    with pytest.raises(ValueError, match="jwk set is invalid"):
        JwkSet.from_json({"keys": [missing]})
    many = []
    for index in range(21):
        item = dict(ec_key.jwk)
        item["kid"] = f"k{index}"
        many.append(item)
    with pytest.raises(ValueError, match="jwk set is invalid"):
        JwkSet.from_json({"keys": many})


def _user(**overrides: object) -> AuthenticatedUser:
    values: dict[str, object] = {
        "user_id": _USER,
        "aal": "aal1",
        "session_id": None,
        "issued_at_s": _NOW - 10,
        "expires_at_s": _NOW + 60,
        "last_auth_s": _NOW - 10,
    }
    values.update(overrides)
    return AuthenticatedUser.model_validate(values)


def test_guards() -> None:
    with pytest.raises(InsufficientAssurance):
        require_aal2(_user())
    require_aal2(_user(aal="aal2"))
    require_recent_login(_user(last_auth_s=_NOW - 300), _NOW)
    with pytest.raises(RecentLoginRequired):
        require_recent_login(_user(last_auth_s=_NOW - 301), _NOW)
    with pytest.raises(RecentLoginRequired):
        require_recent_login(_user(last_auth_s=_NOW + 31), _NOW)
    with pytest.raises(RecentLoginRequired):
        require_recent_login(_user(last_auth_s=None), _NOW)
    with pytest.raises(InsufficientAssurance):
        require_sensitive(_user(aal="aal1", last_auth_s=_NOW), _NOW)
    with pytest.raises(RecentLoginRequired):
        require_sensitive(_user(aal="aal2", last_auth_s=None), _NOW)
    require_sensitive(_user(aal="aal2", last_auth_s=_NOW - 10), _NOW)


def _app(keys: JwkSet, provider_error: bool = False) -> FastAPI:
    def provider(_kid: str | None = None) -> JwkSet:
        if provider_error:
            raise RuntimeError("keys unavailable")
        return keys

    deps = build_auth_dependencies(provider, _ISSUER, _AUDIENCE, lambda: _NOW)
    app = FastAPI()
    install_auth_handlers(app)

    @app.get("/me")
    def me(user: AuthenticatedUser = Depends(deps.current_user)) -> dict[str, str]:
        del user
        return {"ok": "1"}

    @app.get("/mfa")
    def aal2(user: AuthenticatedUser = Depends(deps.aal2_user)) -> dict[str, str]:
        del user
        return {"ok": "1"}

    @app.get("/sensitive")
    def sensitive(user: AuthenticatedUser = Depends(deps.sensitive_user)) -> dict[str, str]:
        del user
        return {"ok": "1"}

    return app


def test_http_mapping_and_no_leaks(caplog: pytest.LogCaptureFixture) -> None:
    ec_key = _Ec()
    keys = _keys(ec_key.jwk)
    token = _sign_es256(
        ec_key.private,
        {"alg": "ES256", "kid": "ec-1"},
        _claims(aal="aal2", amr=[{"method": "totp", "timestamp": _NOW - 10}]),
    )
    aal1 = _sign_es256(ec_key.private, {"alg": "ES256", "kid": "ec-1"}, _claims())
    stale = _sign_es256(
        ec_key.private,
        {"alg": "ES256", "kid": "ec-1"},
        _claims(aal="aal2", amr=[{"method": "totp", "timestamp": _NOW - 400}]),
    )
    client = TestClient(_app(keys))
    with caplog.at_level("DEBUG"):
        ok = client.get("/me", headers={"Authorization": f"Bearer {token}"})
        lower = client.get("/me", headers={"Authorization": f"bearer {token}"})
        missing = client.get("/me")
        two_spaces = client.get("/me", headers={"Authorization": f"Bearer  {token}"})
        two_headers = client.get(
            "/me",
            headers=[("Authorization", f"Bearer {token}"), ("Authorization", f"Bearer {token}")],
        )
        mfa = client.get("/mfa", headers={"Authorization": f"Bearer {aal1}"})
        recent = client.get("/sensitive", headers={"Authorization": f"Bearer {stale}"})
        broken = TestClient(_app(keys, provider_error=True)).get(
            "/me",
            headers={"Authorization": f"Bearer {token}"},
        )
    assert ok.status_code == 200
    assert lower.status_code == 200
    assert missing.status_code == 401
    assert missing.json() == {"error": "unauthorized"}
    assert missing.headers["www-authenticate"] == "Bearer"
    assert two_spaces.status_code == 401
    assert two_spaces.json() == {"error": "unauthorized"}
    assert two_headers.status_code == 401
    assert mfa.status_code == 403
    assert mfa.json() == {"error": "mfa_required"}
    assert recent.status_code == 403
    assert recent.json() == {"error": "recent_login_required"}
    assert broken.status_code == 401
    assert broken.json() == {"error": "unauthorized"}
    blob = caplog.text + ok.text + missing.text + mfa.text + recent.text + broken.text
    assert token not in blob
    assert _USER not in blob
    assert "aal2" not in ok.text + missing.text + mfa.text + recent.text + broken.text


def test_auth_sources_have_no_float_log_or_print() -> None:
    for path in _SOURCE_FILES:
        text = path.read_text(encoding="utf-8")
        assert "float(" not in text
        assert "print(" not in text
        assert "logging" not in text
        assert "logger" not in text
