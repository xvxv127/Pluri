"""AES-256-GCM seal and open. One data key encrypts exactly one message.

Python cannot guarantee that key bytes are wiped from memory. The wipe
below is best effort only: copies may remain in interpreter buffers,
swap, or crash dumps.
"""

from __future__ import annotations

import os
from collections.abc import Callable

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from pluri_api.credentials.errors import DecryptionFailed, InvalidKeyMaterial

KEY_LENGTH = 32
NONCE_LENGTH = 12
TAG_LENGTH = 16

NonceSource = Callable[[int], bytes]


def wipe_bytes(material: bytearray) -> None:
    """Best-effort overwrite. Python cannot guarantee the bytes are gone."""

    for index in range(len(material)):
        material[index] = 0


def _require_nonce(nonce: object) -> bytes:
    if not isinstance(nonce, (bytes, bytearray)) or len(nonce) != NONCE_LENGTH:
        raise InvalidKeyMaterial()
    return bytes(nonce)


def _require_key_bytes(dek: object) -> bytes:
    if not isinstance(dek, (bytes, bytearray)) or len(dek) != KEY_LENGTH:
        raise InvalidKeyMaterial()
    return bytes(dek)


class DataKey:
    """A 32-byte data key that may seal exactly once."""

    def __init__(self, material: bytes) -> None:
        raw = _require_key_bytes(material)
        self._material = bytearray(raw)
        self._sealed = False

    def seal(
        self,
        plaintext: bytes,
        aad: bytes,
        nonce_source: NonceSource | None = None,
    ) -> tuple[bytes, bytes]:
        if self._sealed:
            raise InvalidKeyMaterial()
        if not isinstance(plaintext, (bytes, bytearray)):
            raise InvalidKeyMaterial()
        if not isinstance(aad, (bytes, bytearray)):
            raise InvalidKeyMaterial()
        source = os.urandom if nonce_source is None else nonce_source
        nonce = _require_nonce(source(NONCE_LENGTH))
        key = bytes(self._material)
        try:
            ciphertext = AESGCM(key).encrypt(nonce, bytes(plaintext), bytes(aad))
        finally:
            wipe_bytes(self._material)
            self._sealed = True
        return nonce, ciphertext

    def wipe(self) -> None:
        wipe_bytes(self._material)
        self._sealed = True

    def __repr__(self) -> str:
        return "DataKey()"

    def __str__(self) -> str:
        return "DataKey()"


def seal(
    plaintext: bytes,
    dek: DataKey,
    aad: bytes,
    nonce_source: NonceSource | None = None,
) -> tuple[bytes, bytes]:
    """Seal one message. ``dek`` must be a DataKey so a second seal is refused."""

    if not isinstance(dek, DataKey):
        raise InvalidKeyMaterial()
    return dek.seal(plaintext, aad, nonce_source)


def open(
    ciphertext: bytes,
    nonce: bytes,
    dek: bytes,
    aad: bytes,
) -> bytes:
    """Open one message. Every library failure becomes DecryptionFailed."""

    try:
        key = _require_key_bytes(dek)
        nonce_bytes = _require_nonce(nonce)
        if not isinstance(ciphertext, (bytes, bytearray)) or len(ciphertext) < TAG_LENGTH:
            raise DecryptionFailed()
        if not isinstance(aad, (bytes, bytearray)):
            raise DecryptionFailed()
        return AESGCM(key).decrypt(nonce_bytes, bytes(ciphertext), bytes(aad))
    except DecryptionFailed:
        raise
    except (InvalidTag, InvalidKeyMaterial, ValueError, TypeError):
        raise DecryptionFailed() from None
    except Exception:
        raise DecryptionFailed() from None
