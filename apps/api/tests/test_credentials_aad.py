"""Canonical associated data is unambiguous and stable."""

import pytest
from tests.test_credentials_support import context

from pluri_api.credentials.context import CredentialContext
from pluri_api.credentials.errors import InvalidContext
from pluri_api.domain.enums import ExchangeEnvironment

# Built from the fixed inputs in test_to_aad_golden_bytes.
_GOLDEN_AAD = bytes.fromhex(
    "706c7572692e63726564656e7469616c732e616164"
    "01"
    "0000000161"
    "0000000162"
    "0000000163"
    "00000007544553544e4554"
    "0000000164"
    "0000000131"
    "0000000131"
)


def test_field_boundary_shift_cannot_collide() -> None:
    left = context(user_id="ab", account_id="c")
    right = context(user_id="a", account_id="bc")
    assert left.to_aad() != right.to_aad()


def test_to_aad_golden_bytes() -> None:
    ctx = CredentialContext(
        user_id="a",
        account_id="b",
        exchange_code="c",
        environment=ExchangeEnvironment.TESTNET,
        record_id="d",
        schema_version=1,
        credential_version=1,
    )
    assert ctx.to_aad() == _GOLDEN_AAD
    assert ctx.to_aad() == ctx.to_aad()


@pytest.mark.parametrize(
    "overrides",
    [
        {"user_id": ""},
        {"account_id": ""},
        {"exchange_code": ""},
        {"record_id": ""},
        {"schema_version": 0},
        {"credential_version": 0},
        {"schema_version": True},
        {"environment": "TESTNET"},
    ],
)
def test_bad_context_values_are_rejected(overrides: dict[str, object]) -> None:
    with pytest.raises(InvalidContext) as caught:
        context(**overrides)
    text = f"{caught.value} {caught.value!r}"
    assert "user-1" not in text
    assert "TESTNET" not in text
