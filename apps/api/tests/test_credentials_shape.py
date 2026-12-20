"""Secret shape checks reject bad dicts without echoing values."""

import logging

import pytest
from pydantic import SecretStr

from pluri_api.credentials.envelope import canonical_secret_bytes
from pluri_api.credentials.errors import InvalidSecretShape

_GENERIC = "invalid secret shape"
_SURROGATE = "ab" + chr(0xD800) + "cd"


def test_empty_or_oversized_secrets_are_rejected() -> None:
    with pytest.raises(InvalidSecretShape) as empty:
        canonical_secret_bytes({})
    assert str(empty.value) == "invalid secret shape"
    assert repr(empty.value) == "InvalidSecretShape()"
    too_many = {f"k{index}": SecretStr("v") for index in range(17)}
    with pytest.raises(InvalidSecretShape):
        canonical_secret_bytes(too_many)
    with pytest.raises(InvalidSecretShape):
        canonical_secret_bytes({"k": SecretStr("")})
    with pytest.raises(InvalidSecretShape):
        canonical_secret_bytes({"k": SecretStr("x" * 4097)})


def test_canonical_json_is_sorted_and_compact() -> None:
    raw = canonical_secret_bytes(
        {"b": SecretStr("two"), "a": SecretStr("one")}
    )
    assert raw == b'{"a":"one","b":"two"}'


def _assert_shape_error(caught: pytest.ExceptionInfo[InvalidSecretShape]) -> None:
    assert type(caught.value) is InvalidSecretShape
    assert str(caught.value) == _GENERIC
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__ is True


@pytest.mark.parametrize(
    "secrets",
    [
        {"k": SecretStr(_SURROGATE)},
        {_SURROGATE: SecretStr("value")},
        {"k": SecretStr(chr(0xD800))},
        {chr(0xD800): SecretStr("value")},
    ],
)
def test_lone_surrogate_is_rejected_without_leak(
    secrets: dict[str, SecretStr],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    with pytest.raises(InvalidSecretShape) as caught:
        canonical_secret_bytes(secrets)
    _assert_shape_error(caught)
    assert caplog.text == ""
    assert chr(0xD800) not in str(caught.value)
    assert chr(0xD800) not in repr(caught.value)
