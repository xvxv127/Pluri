"""Verify a Supabase-style access token. Fail closed. No network."""

from __future__ import annotations

import base64
import json
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding
from cryptography.hazmat.primitives.asymmetric.ec import EllipticCurvePublicKey
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

from pluri_api.auth.keys import JwkSet
from pluri_api.auth.models import AuthenticatedUser, AuthFailed

_MAX_TOKEN = 8192
_FORBIDDEN_HEADERS = ("crit", "jku", "x5u", "jwk", "x5c")
_ALLOWED_ALGS = frozenset({"ES256", "RS256"})


def verify_access_token(
    token: str,
    keys: JwkSet,
    *,
    issuer: str,
    audience: str,
    now_s: int,
    leeway_s: int = 30,
) -> AuthenticatedUser:
    if not isinstance(token, str) or token == "" or len(token) > _MAX_TOKEN:
        raise AuthFailed()
    if isinstance(now_s, bool) or not isinstance(now_s, int):
        raise AuthFailed()
    if isinstance(leeway_s, bool) or not isinstance(leeway_s, int) or leeway_s < 0:
        raise AuthFailed()
    parts = token.split(".")
    if len(parts) != 3:
        raise AuthFailed()
    header = _json_object(_b64url_decode(parts[0]))
    _check_header(header)
    kid = header.get("kid")
    alg = header.get("alg")
    if not isinstance(kid, str) or kid == "":
        raise AuthFailed()
    if not isinstance(alg, str) or alg not in _ALLOWED_ALGS:
        raise AuthFailed()
    public = keys.get(kid)
    if public is None or public.alg != alg:
        raise AuthFailed()
    signature = _b64url_decode(parts[2])
    signing_input = f"{parts[0]}.{parts[1]}".encode("ascii")
    _verify_signature(alg, public.key, signing_input, signature)
    payload = _json_object(_b64url_decode(parts[1]))
    return _user_from_payload(payload, issuer, audience, now_s, leeway_s)


def _check_header(header: dict[str, Any]) -> None:
    if any(name in header for name in _FORBIDDEN_HEADERS):
        raise AuthFailed()


def _verify_signature(
    alg: str,
    key: EllipticCurvePublicKey | RSAPublicKey,
    signing_input: bytes,
    signature: bytes,
) -> None:
    try:
        if alg == "ES256":
            if not isinstance(key, EllipticCurvePublicKey) or len(signature) != 64:
                raise AuthFailed()
            r = int.from_bytes(signature[:32], "big")
            s = int.from_bytes(signature[32:], "big")
            key.verify(encode_dss_signature(r, s), signing_input, ec.ECDSA(hashes.SHA256()))
            return
        if not isinstance(key, RSAPublicKey):
            raise AuthFailed()
        key.verify(signature, signing_input, padding.PKCS1v15(), hashes.SHA256())
    except (InvalidSignature, AuthFailed, ValueError):
        raise AuthFailed() from None


def _user_from_payload(
    payload: dict[str, Any],
    issuer: str,
    audience: str,
    now_s: int,
    leeway_s: int,
) -> AuthenticatedUser:
    sub = payload.get("sub")
    if not isinstance(sub, str) or sub == "" or len(sub) > 128:
        raise AuthFailed()
    exp = _require_int(payload.get("exp"))
    iat = _require_int(payload.get("iat"))
    if payload.get("iss") != issuer:
        raise AuthFailed()
    if not _audience_ok(payload.get("aud"), audience):
        raise AuthFailed()
    if payload.get("role") != "authenticated":
        raise AuthFailed()
    if exp <= now_s - leeway_s:
        raise AuthFailed()
    if iat > now_s + leeway_s:
        raise AuthFailed()
    if "nbf" in payload:
        nbf = _require_int(payload.get("nbf"))
        if nbf > now_s + leeway_s:
            raise AuthFailed()
    aal = payload.get("aal", "aal1")
    if aal not in {"aal1", "aal2"}:
        raise AuthFailed()
    session_id = payload.get("session_id")
    if session_id is not None and not isinstance(session_id, str):
        raise AuthFailed()
    return AuthenticatedUser(
        user_id=sub,
        aal=aal,
        session_id=session_id,
        issued_at_s=iat,
        expires_at_s=exp,
        last_auth_s=_last_auth_s(payload.get("amr")),
    )


def _audience_ok(value: object, audience: str) -> bool:
    if value == audience:
        return True
    return isinstance(value, list) and audience in value


def _last_auth_s(amr: object) -> int | None:
    if not isinstance(amr, list):
        return None
    newest: int | None = None
    for item in amr:
        if not isinstance(item, dict):
            continue
        stamp = item.get("timestamp")
        if isinstance(stamp, bool) or not isinstance(stamp, int):
            continue
        if newest is None or stamp > newest:
            newest = stamp
    return newest


def _require_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise AuthFailed()
    return value


def _json_object(raw: bytes) -> dict[str, Any]:
    try:
        text = raw.decode("utf-8")
        parsed = json.loads(
            text,
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_reject_constant,
        )
    except (UnicodeDecodeError, ValueError, json.JSONDecodeError):
        raise AuthFailed() from None
    if not isinstance(parsed, dict):
        raise AuthFailed()
    return parsed


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    found: dict[str, Any] = {}
    for key, value in pairs:
        if key in found:
            raise ValueError("duplicate")
        found[key] = value
    return found


def _reject_constant(name: str) -> None:
    del name
    raise ValueError("constant")


def _b64url_decode(segment: str) -> bytes:
    if segment == "" or "=" in segment:
        raise AuthFailed()
    pad = (-len(segment)) % 4
    try:
        return base64.urlsafe_b64decode(segment + ("=" * pad))
    except (ValueError, TypeError):
        raise AuthFailed() from None
