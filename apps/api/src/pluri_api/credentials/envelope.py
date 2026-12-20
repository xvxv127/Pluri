"""Envelope seal and open. The cipher cannot open. The opener cannot seal."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from pydantic import SecretStr

from pluri_api.credentials.context import CredentialContext
from pluri_api.credentials.crypto import DataKey, seal, wipe_bytes
from pluri_api.credentials.crypto import open as open_aead
from pluri_api.credentials.errors import DecryptionFailed, InvalidContext, InvalidSecretShape
from pluri_api.credentials.key_service import KeyUnwrapper, KeyWrapper

_MAX_FIELDS = 16
_MAX_VALUE_CHARS = 4096
_FINGERPRINT_DOMAIN = b"pluri.credentials.fingerprint.v1"


def canonical_secret_bytes(secrets: dict[str, SecretStr]) -> bytes:
    """Validate shape, then emit canonical JSON bytes. Messages carry no values."""

    if not isinstance(secrets, dict) or secrets == {}:
        raise InvalidSecretShape()
    if len(secrets) > _MAX_FIELDS:
        raise InvalidSecretShape()
    plain: dict[str, str] = {}
    try:
        for key, value in secrets.items():
            if not isinstance(key, str) or key == "":
                raise InvalidSecretShape()
            if len(key) > _MAX_VALUE_CHARS:
                raise InvalidSecretShape()
            key.encode("utf-8")
            if not isinstance(value, SecretStr):
                raise InvalidSecretShape()
            text = value.get_secret_value()
            if not isinstance(text, str) or text == "":
                raise InvalidSecretShape()
            if len(text) > _MAX_VALUE_CHARS:
                raise InvalidSecretShape()
            text.encode("utf-8")
            plain[key] = text
        return json.dumps(
            plain, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
    except InvalidSecretShape:
        raise
    except Exception:
        raise InvalidSecretShape() from None


def fingerprint_for(canonical_plaintext: bytes) -> str:
    """Short display value. Safe only because the secrets are high-entropy random keys.

    A low-entropy password would be guessable from eight hex characters of a
    hash. Exchange agent keys and API secrets are random, so this display
    value is not a practical oracle.
    Identical secrets give identical fingerprints, so a database holder can
    see that two records share a secret; acceptable for random keys.
    """

    digest = hashlib.sha256(_FINGERPRINT_DOMAIN + canonical_plaintext).hexdigest()
    return digest[:8]


@dataclass(frozen=True)
class SealedSecret:
    """Stored ciphertext material. Repr and str show field names and lengths only."""

    ciphertext: bytes
    nonce: bytes
    wrapped_dek: bytes
    master_key_id: str
    master_key_version: int
    fingerprint: str
    schema_version: int
    credential_version: int

    def __repr__(self) -> str:
        return (
            "SealedSecret("
            f"ciphertext_len={len(self.ciphertext)}, "
            f"nonce_len={len(self.nonce)}, "
            f"wrapped_dek_len={len(self.wrapped_dek)}, "
            f"master_key_id_len={len(self.master_key_id)}, "
            f"master_key_version_len={len(str(self.master_key_version))}, "
            f"fingerprint_len={len(self.fingerprint)}, "
            f"schema_version_len={len(str(self.schema_version))}, "
            f"credential_version_len={len(str(self.credential_version))})"
        )

    def __str__(self) -> str:
        return repr(self)


class EnvelopeCipher:
    """Wrap-only envelope. There is no open method."""

    def __init__(self, wrapper: KeyWrapper) -> None:
        self._wrapper = wrapper

    def seal_secret(
        self, secrets: dict[str, SecretStr], context: CredentialContext
    ) -> SealedSecret:
        if not isinstance(context, CredentialContext):
            raise InvalidContext()
        canonical = canonical_secret_bytes(secrets)
        generated = self._wrapper.generate_data_key(context)
        raw_dek = generated.plaintext_dek
        dek_bytes = raw_dek if isinstance(raw_dek, bytearray) else bytearray(raw_dek)
        data_key: DataKey | None = None
        try:
            data_key = DataKey(bytes(dek_bytes))
            nonce, ciphertext = seal(canonical, data_key, context.to_aad())
        finally:
            wipe_bytes(dek_bytes)
            if data_key is not None:
                data_key.wipe()
        return SealedSecret(
            ciphertext=ciphertext,
            nonce=nonce,
            wrapped_dek=generated.wrapped_dek,
            master_key_id=generated.master_key_id,
            master_key_version=generated.master_key_version,
            fingerprint=fingerprint_for(canonical),
            schema_version=context.schema_version,
            credential_version=context.credential_version,
        )

    def __repr__(self) -> str:
        return "EnvelopeCipher()"

    def __str__(self) -> str:
        return "EnvelopeCipher()"


class EnvelopeOpener:
    """Unwrap-only envelope. There is no seal method."""

    def __init__(self, unwrapper: KeyUnwrapper) -> None:
        self._unwrapper = unwrapper

    def open_secret(
        self, sealed: SealedSecret, context: CredentialContext
    ) -> dict[str, SecretStr]:
        if not isinstance(sealed, SealedSecret) or not isinstance(context, CredentialContext):
            raise DecryptionFailed()
        if (
            sealed.schema_version != context.schema_version
            or sealed.credential_version != context.credential_version
        ):
            raise DecryptionFailed()
        dek = self._unwrapper.unwrap_data_key(
            sealed.wrapped_dek,
            sealed.master_key_id,
            sealed.master_key_version,
            context,
        )
        dek_buf = bytearray(dek)
        try:
            plaintext = open_aead(sealed.ciphertext, sealed.nonce, bytes(dek_buf), context.to_aad())
            loaded = json.loads(plaintext.decode("utf-8"))
            if not isinstance(loaded, dict):
                raise DecryptionFailed()
            opened: dict[str, SecretStr] = {}
            for key, value in loaded.items():
                if not isinstance(key, str) or not isinstance(value, str):
                    raise DecryptionFailed()
                opened[key] = SecretStr(value)
            return opened
        except DecryptionFailed:
            raise
        except Exception:
            raise DecryptionFailed() from None
        finally:
            wipe_bytes(dek_buf)

    def __repr__(self) -> str:
        return "EnvelopeOpener()"

    def __str__(self) -> str:
        return "EnvelopeOpener()"
