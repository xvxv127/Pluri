"""Fake master-key versions: old records open until the old version is disabled."""

import pytest
from tests.test_credentials_support import context, hyperliquid_secrets, pair

from pluri_api.credentials.errors import KeyServiceUnavailable


def test_old_sealed_record_opens_until_old_master_version_is_disabled() -> None:
    service, cipher, opener = pair()
    ctx = context()
    secrets = hyperliquid_secrets()
    sealed = cipher.seal_secret(secrets, ctx)
    old_version = sealed.master_key_version
    service.add_master_key_version()
    opened = opener.open_secret(sealed, ctx)
    assert opened["hl_testnet_agent_private_key"].get_secret_value() == secrets[
        "hl_testnet_agent_private_key"
    ].get_secret_value()
    service.disable_master_key_version(old_version)
    with pytest.raises(KeyServiceUnavailable):
        opener.open_secret(sealed, ctx)
