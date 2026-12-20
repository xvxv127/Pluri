"""Nonces and data keys stay unique. A data key seals once."""

import pytest
from tests.test_credentials_support import context, hyperliquid_secrets, pair

from pluri_api.credentials.crypto import DataKey, seal
from pluri_api.credentials.errors import InvalidKeyMaterial
from pluri_api.credentials.fake_key_service import KeyServiceRole


def test_two_thousand_seals_have_unique_nonces_and_wrapped_deks() -> None:
    service, cipher, _opener = pair()
    ctx = context()
    secrets = hyperliquid_secrets()
    nonces: set[bytes] = set()
    wrapped: set[bytes] = set()
    for _ in range(2000):
        sealed = cipher.seal_secret(secrets, ctx)
        nonces.add(sealed.nonce)
        wrapped.add(sealed.wrapped_dek)
    assert len(nonces) == 2000
    assert len(wrapped) == 2000
    assert service is not None


def test_data_key_refuses_a_second_seal() -> None:
    dek = DataKey(bytes([7]) * 32)
    seal(b"one", dek, b"aad")
    with pytest.raises(InvalidKeyMaterial):
        seal(b"two", dek, b"aad")


def test_wrong_length_nonce_from_injectable_source_is_rejected() -> None:
    dek = DataKey(bytes([7]) * 32)

    def short_nonce(_length: int) -> bytes:
        return b"\x01" * 11

    with pytest.raises(InvalidKeyMaterial):
        seal(b"plain", dek, b"aad", short_nonce)


def test_key_length_other_than_32_is_rejected() -> None:
    with pytest.raises(InvalidKeyMaterial):
        DataKey(bytes([7]) * 16)
    with pytest.raises(InvalidKeyMaterial):
        DataKey(bytes([7]) * 31)


def test_api_handle_is_used_for_seal_uniqueness_setup() -> None:
    service, _cipher, _opener = pair()
    generated = service.handle(KeyServiceRole.API).generate_data_key(context())
    assert len(generated.plaintext_dek) == 32
