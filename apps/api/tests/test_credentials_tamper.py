"""Tamper and context binding fail closed with one generic message."""

from dataclasses import replace

import pytest
from tests.test_credentials_support import context, hyperliquid_secrets, pair

from pluri_api.credentials.crypto import open as open_aead
from pluri_api.credentials.errors import DecryptionFailed
from pluri_api.credentials.fake_key_service import KeyServiceRole
from pluri_api.domain.enums import ExchangeEnvironment

_GENERIC = "decryption failed"


def _flip(data: bytes, index: int = 0) -> bytes:
    buf = bytearray(data)
    buf[index] ^= 0x01
    return bytes(buf)


def _assert_generic(caught: pytest.ExceptionInfo[DecryptionFailed]) -> None:
    assert str(caught.value) == _GENERIC
    assert repr(caught.value) == "DecryptionFailed()"


@pytest.mark.parametrize(
    "field",
    ["ciphertext", "nonce", "wrapped_dek", "master_key_id", "master_key_version"],
)
def test_tamper_fails_with_generic_decryption_error(field: str) -> None:
    service, cipher, opener = pair()
    ctx = context()
    sealed = cipher.seal_secret(hyperliquid_secrets(), ctx)
    if field == "ciphertext":
        tampered = replace(sealed, ciphertext=_flip(sealed.ciphertext))
    elif field == "nonce":
        tampered = replace(sealed, nonce=_flip(sealed.nonce))
    elif field == "wrapped_dek":
        tampered = replace(sealed, wrapped_dek=_flip(sealed.wrapped_dek))
    elif field == "master_key_id":
        tampered = replace(sealed, master_key_id=sealed.master_key_id + "x")
    else:
        tampered = replace(sealed, master_key_version=sealed.master_key_version + 1)
    with pytest.raises(DecryptionFailed) as caught:
        opener.open_secret(tampered, ctx)
    _assert_generic(caught)
    assert service is not None


def test_tag_area_flip_fails_closed() -> None:
    _service, cipher, opener = pair()
    ctx = context()
    sealed = cipher.seal_secret(hyperliquid_secrets(), ctx)
    tampered = replace(sealed, ciphertext=_flip(sealed.ciphertext, -1))
    with pytest.raises(DecryptionFailed) as caught:
        opener.open_secret(tampered, ctx)
    _assert_generic(caught)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("user_id", "user-2"),
        ("account_id", "account-2"),
        ("exchange_code", "other"),
        ("environment", ExchangeEnvironment.LIVE),
        ("record_id", "record-2"),
        ("schema_version", 2),
        ("credential_version", 2),
    ],
)
def test_each_context_field_is_bound_on_open(field: str, value: object) -> None:
    service, cipher, opener = pair()
    ctx = context()
    sealed = cipher.seal_secret(hyperliquid_secrets(), ctx)
    other = context(**{field: value})
    with pytest.raises(DecryptionFailed) as caught:
        opener.open_secret(sealed, other)
    _assert_generic(caught)

    worker = service.handle(KeyServiceRole.WORKER)
    with pytest.raises(DecryptionFailed) as unwrap_caught:
        worker.unwrap_data_key(
            sealed.wrapped_dek,
            sealed.master_key_id,
            sealed.master_key_version,
            other,
        )
    _assert_generic(unwrap_caught)

    dek = worker.unwrap_data_key(
        sealed.wrapped_dek,
        sealed.master_key_id,
        sealed.master_key_version,
        ctx,
    )
    with pytest.raises(DecryptionFailed) as data_caught:
        open_aead(sealed.ciphertext, sealed.nonce, dek, other.to_aad())
    _assert_generic(data_caught)


def test_ciphertext_moved_to_another_user_fails() -> None:
    _service, cipher, opener = pair()
    sealed = cipher.seal_secret(hyperliquid_secrets(), context())
    with pytest.raises(DecryptionFailed) as caught:
        opener.open_secret(sealed, context(user_id="user-other"))
    _assert_generic(caught)
