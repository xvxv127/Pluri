"""Role split: API wraps, worker unwraps, rotation does both."""

import pytest
from tests.test_credentials_support import context, hyperliquid_secrets

from pluri_api.credentials.envelope import EnvelopeCipher, EnvelopeOpener
from pluri_api.credentials.errors import KeyServiceDenied
from pluri_api.credentials.fake_key_service import FakeKeyService, KeyServiceRole


def test_api_role_cannot_unwrap() -> None:
    service = FakeKeyService()
    api = service.handle(KeyServiceRole.API)
    generated = api.generate_data_key(context())
    with pytest.raises(KeyServiceDenied):
        api.unwrap_data_key(
            generated.wrapped_dek,
            generated.master_key_id,
            generated.master_key_version,
            context(),
        )


def test_worker_role_cannot_generate_or_wrap() -> None:
    service = FakeKeyService()
    worker = service.handle(KeyServiceRole.WORKER)
    with pytest.raises(KeyServiceDenied):
        worker.generate_data_key(context())
    with pytest.raises(KeyServiceDenied):
        worker.wrap_data_key(bytes([7]) * 32, context())


def test_rotation_role_can_wrap_and_unwrap() -> None:
    service = FakeKeyService()
    rotation = service.handle(KeyServiceRole.ROTATION)
    generated = rotation.generate_data_key(context())
    opened = rotation.unwrap_data_key(
        generated.wrapped_dek,
        generated.master_key_id,
        generated.master_key_version,
        context(),
    )
    assert opened == generated.plaintext_dek
    wrapped, key_id, version = rotation.wrap_data_key(opened, context())
    assert key_id == generated.master_key_id
    assert version == generated.master_key_version
    assert wrapped != b""


def test_cipher_has_no_open_and_opener_has_no_seal() -> None:
    service = FakeKeyService()
    cipher = EnvelopeCipher(service.handle(KeyServiceRole.API))
    opener = EnvelopeOpener(service.handle(KeyServiceRole.WORKER))
    assert hasattr(cipher, "seal_secret")
    assert not hasattr(cipher, "open")
    assert not hasattr(cipher, "open_secret")
    assert hasattr(opener, "open_secret")
    assert not hasattr(opener, "seal")
    assert not hasattr(opener, "seal_secret")
    sealed = cipher.seal_secret(hyperliquid_secrets(), context())
    opened = opener.open_secret(sealed, context())
    assert set(opened) == set(hyperliquid_secrets())
