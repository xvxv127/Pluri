"""Injected key-service faults fail closed and return nothing."""

import pytest
from tests.test_credentials_support import context, hyperliquid_secrets, pair

from pluri_api.credentials.errors import (
    KeyServiceDenied,
    KeyServiceTimeout,
    KeyServiceUnavailable,
)
from pluri_api.credentials.fake_key_service import FakeFault

_FAULTS = [
    (FakeFault.UNAVAILABLE, KeyServiceUnavailable),
    (FakeFault.DENIED, KeyServiceDenied),
    (FakeFault.TIMEOUT, KeyServiceTimeout),
]


@pytest.mark.parametrize(("fault", "error"), _FAULTS)
def test_seal_fault_fails_closed(fault: FakeFault, error: type[Exception]) -> None:
    service, cipher, _opener = pair()
    service.inject_fault(fault)
    with pytest.raises(error):
        cipher.seal_secret(hyperliquid_secrets(), context())


@pytest.mark.parametrize(("fault", "error"), _FAULTS)
def test_open_fault_fails_closed(fault: FakeFault, error: type[Exception]) -> None:
    service, cipher, opener = pair()
    sealed = cipher.seal_secret(hyperliquid_secrets(), context())
    service.inject_fault(fault)
    with pytest.raises(error):
        opener.open_secret(sealed, context())
