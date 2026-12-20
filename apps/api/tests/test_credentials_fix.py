"""C1 review fixes: short DEK wipe and rewrap of a missing master version."""

import pytest
from tests.test_credentials_support import context, hyperliquid_secrets

from pluri_api.credentials.context import CredentialContext
from pluri_api.credentials.envelope import EnvelopeCipher
from pluri_api.credentials.errors import InvalidKeyMaterial, KeyServiceUnavailable
from pluri_api.credentials.fake_key_service import FakeKeyService, KeyServiceRole
from pluri_api.credentials.key_service import GeneratedDataKey


class ShortDekWrapper:
    """Test double that returns a 31-byte DEK in a bytearray the test can inspect."""

    def __init__(self) -> None:
        self.buffer = bytearray([7] * 31)

    def generate_data_key(self, context: CredentialContext) -> GeneratedDataKey:
        return GeneratedDataKey(
            plaintext_dek=self.buffer,  # type: ignore[arg-type]
            wrapped_dek=b"\x00" * 60,
            master_key_id="fake-master",
            master_key_version=1,
        )


def test_short_dek_is_rejected_and_the_buffer_is_wiped() -> None:
    wrapper = ShortDekWrapper()
    cipher = EnvelopeCipher(wrapper)
    with pytest.raises(InvalidKeyMaterial) as caught:
        cipher.seal_secret(hyperliquid_secrets(), context())
    assert str(caught.value) == "invalid key material"
    assert wrapper.buffer == bytearray(31)


def test_rewrap_to_a_missing_or_disabled_version_is_unavailable() -> None:
    service = FakeKeyService()
    rotation = service.handle(KeyServiceRole.ROTATION)
    ctx = context()
    generated = rotation.generate_data_key(ctx)
    with pytest.raises(KeyServiceUnavailable):
        rotation.rewrap_data_key(
            generated.wrapped_dek,
            generated.master_key_id,
            generated.master_key_version,
            99,
            ctx,
        )
    new_version = service.add_master_key_version()
    wrapped, version = rotation.rewrap_data_key(
        generated.wrapped_dek,
        generated.master_key_id,
        generated.master_key_version,
        new_version,
        ctx,
    )
    assert version == new_version
    assert wrapped != b""
    service.disable_master_key_version(new_version)
    with pytest.raises(KeyServiceUnavailable):
        rotation.rewrap_data_key(
            generated.wrapped_dek,
            generated.master_key_id,
            generated.master_key_version,
            new_version,
            ctx,
        )
