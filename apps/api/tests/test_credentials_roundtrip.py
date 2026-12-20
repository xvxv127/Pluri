"""Envelope roundtrip. No network and no real key."""

from hypothesis import given
from hypothesis import strategies as st
from pydantic import SecretStr
from tests.test_credentials_support import (
    api_key_secrets,
    context,
    hyperliquid_secrets,
    pair,
)

from pluri_api.credentials.envelope import SealedSecret


def _assert_roundtrip(secrets: dict[str, SecretStr]) -> SealedSecret:
    _service, cipher, opener = pair()
    ctx = context()
    sealed = cipher.seal_secret(secrets, ctx)
    opened = opener.open_secret(sealed, ctx)
    assert {key: value.get_secret_value() for key, value in opened.items()} == {
        key: value.get_secret_value() for key, value in secrets.items()
    }
    return sealed


def test_hyperliquid_shaped_roundtrip() -> None:
    sealed = _assert_roundtrip(hyperliquid_secrets())
    assert len(sealed.fingerprint) == 8
    assert sealed.nonce != b""
    assert sealed.ciphertext != b""


def test_api_key_venue_roundtrip() -> None:
    _assert_roundtrip(api_key_secrets())


@given(
    st.dictionaries(
        keys=st.text(min_size=1, max_size=32).filter(lambda item: item.strip() != ""),
        values=st.text(min_size=1, max_size=64),
        min_size=1,
        max_size=16,
    )
)
def test_hypothesis_roundtrip_for_valid_dicts(raw: dict[str, str]) -> None:
    secrets = {key: SecretStr(value) for key, value in raw.items()}
    _assert_roundtrip(secrets)
