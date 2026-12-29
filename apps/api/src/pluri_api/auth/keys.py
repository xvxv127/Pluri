"""Parse a JWKS into public keys. No network and no file reading."""

from __future__ import annotations

import base64
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ec import (
    SECP256R1,
    EllipticCurvePublicKey,
    EllipticCurvePublicNumbers,
)
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey, RSAPublicNumbers

_INVALID = "jwk set is invalid"
_MAX_KEYS = 20
_PRIVATE_MEMBERS = ("d", "p", "q", "dp", "dq", "qi")


class PublicKey:
    """One accepted verification key."""

    def __init__(self, kid: str, alg: str, key: EllipticCurvePublicKey | RSAPublicKey) -> None:
        self.kid = kid
        self.alg = alg
        self.key = key


class JwkSet:
    """kid to public key. An empty set refuses every token."""

    def __init__(self, keys: dict[str, PublicKey]) -> None:
        self._keys = keys

    @classmethod
    def from_json(cls, obj: dict) -> JwkSet:
        if not isinstance(obj, dict):
            raise ValueError(_INVALID)
        raw_keys = obj.get("keys")
        if not isinstance(raw_keys, list) or len(raw_keys) > _MAX_KEYS:
            raise ValueError(_INVALID)
        found: dict[str, PublicKey] = {}
        for item in raw_keys:
            parsed = _parse_jwk(item)
            if parsed.kid in found:
                raise ValueError(_INVALID)
            found[parsed.kid] = parsed
        return cls(found)

    @classmethod
    def from_json_for_cache(cls, obj: object) -> JwkSet:
        """Keep only ES256 and RS256 public keys. Skip anything else."""
        if not isinstance(obj, dict):
            raise ValueError(_INVALID)
        raw_keys = obj.get("keys")
        if not isinstance(raw_keys, list) or len(raw_keys) > _MAX_KEYS:
            raise ValueError(_INVALID)
        found: dict[str, PublicKey] = {}
        for item in raw_keys:
            if not isinstance(item, dict):
                continue
            alg = item.get("alg")
            if alg not in {"ES256", "RS256"}:
                continue
            try:
                parsed = _parse_jwk(item)
            except ValueError:
                continue
            if parsed.kid in found:
                continue
            found[parsed.kid] = parsed
        return cls(found)

    def get(self, kid: str) -> PublicKey | None:
        return self._keys.get(kid)

    def is_empty(self) -> bool:
        return len(self._keys) == 0


def _parse_jwk(item: object) -> PublicKey:
    if not isinstance(item, dict):
        raise ValueError(_INVALID)
    if any(member in item for member in _PRIVATE_MEMBERS):
        raise ValueError(_INVALID)
    kid = item.get("kid")
    if not isinstance(kid, str) or kid == "":
        raise ValueError(_INVALID)
    kty = item.get("kty")
    if kty == "EC":
        return _ec_key(kid, item)
    if kty == "RSA":
        return _rsa_key(kid, item)
    raise ValueError(_INVALID)


def _ec_key(kid: str, item: dict[str, Any]) -> PublicKey:
    if item.get("crv") != "P-256":
        raise ValueError(_INVALID)
    alg = item.get("alg")
    if alg is not None and alg != "ES256":
        raise ValueError(_INVALID)
    x = _b64url_int(item.get("x"))
    y = _b64url_int(item.get("y"))
    try:
        key = EllipticCurvePublicNumbers(x, y, SECP256R1()).public_key()
    except ValueError:
        raise ValueError(_INVALID) from None
    return PublicKey(kid, "ES256", key)


def _rsa_key(kid: str, item: dict[str, Any]) -> PublicKey:
    alg = item.get("alg")
    if alg is not None and alg != "RS256":
        raise ValueError(_INVALID)
    modulus = _b64url_int(item.get("n"))
    exponent = _b64url_int(item.get("e"))
    if modulus.bit_length() < 2048:
        raise ValueError(_INVALID)
    try:
        key = RSAPublicNumbers(exponent, modulus).public_key()
    except ValueError:
        raise ValueError(_INVALID) from None
    return PublicKey(kid, "RS256", key)


def _b64url_int(value: object) -> int:
    if not isinstance(value, str) or value == "" or "=" in value:
        raise ValueError(_INVALID)
    pad = (-len(value)) % 4
    try:
        raw = base64.urlsafe_b64decode(value + ("=" * pad))
    except (ValueError, TypeError):
        raise ValueError(_INVALID) from None
    if not raw:
        raise ValueError(_INVALID)
    return int.from_bytes(raw, "big")
