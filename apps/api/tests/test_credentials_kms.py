"""KMS adapter tests. Fake client only. No network and no AWS."""

from __future__ import annotations

import os
import sys
import types
from collections.abc import Callable
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st
from tests.test_credentials_support import context, hyperliquid_secrets

from pluri_api.credentials.context import CredentialContext
from pluri_api.credentials.envelope import EnvelopeCipher, EnvelopeOpener
from pluri_api.credentials.errors import (
    DecryptionFailed,
    KeyServiceDenied,
    KeyServiceTimeout,
    KeyServiceUnavailable,
)
from pluri_api.credentials.kms_key_service import (
    InvalidKmsConfig,
    KmsConfig,
    KmsKeyRewrapper,
    KmsKeyUnwrapper,
    KmsKeyWrapper,
    default_kms_client,
    kms_encryption_context,
)
from pluri_api.domain.enums import ExchangeEnvironment

_REGION = "eu-central-1"
_ARN_1 = "arn:aws:kms:eu-central-1:000000000000:key/test-key-1"
_ARN_2 = "arn:aws:kms:eu-central-1:000000000000:key/test-key-2"
_AWS_MESSAGE = "User is not authorized to perform kms:Decrypt on this key"
_REQUEST_ID = "req-should-never-leak"


class _AwsError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(_AWS_MESSAGE)
        self.response = {
            "Error": {"Code": code, "Message": _AWS_MESSAGE},
            "ResponseMetadata": {"RequestId": _REQUEST_ID},
        }


class _NamedError(Exception):
    pass


class _FakeKms:
    """In-memory stand-in that binds ciphertext to key ARN and context."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []
        self._store: dict[bytes, tuple[bytes, str, dict[str, str]]] = {}
        self.fault: BaseException | None = None
        self.plaintext_override: bytes | None = None

    def generate_data_key(self, **kwargs: object) -> dict[str, object]:
        self.calls.append(("generate_data_key", dict(kwargs)))
        self._raise_if_fault()
        key_id = kwargs["KeyId"]
        context_map = kwargs["EncryptionContext"]
        assert isinstance(key_id, str)
        assert isinstance(context_map, dict)
        plaintext = os.urandom(32)
        blob = os.urandom(48)
        self._store[blob] = (plaintext, key_id, dict(context_map))
        return {"Plaintext": plaintext, "CiphertextBlob": blob, "KeyId": key_id}

    def decrypt(self, **kwargs: object) -> dict[str, object]:
        self.calls.append(("decrypt", dict(kwargs)))
        self._raise_if_fault()
        blob = kwargs["CiphertextBlob"]
        key_id = kwargs["KeyId"]
        context_map = kwargs["EncryptionContext"]
        stored = self._store.get(blob) if isinstance(blob, bytes) else None
        if stored is None or stored[1] != key_id or stored[2] != context_map:
            raise _AwsError("InvalidCiphertextException")
        plaintext = self.plaintext_override if self.plaintext_override is not None else stored[0]
        return {"Plaintext": plaintext, "KeyId": key_id}

    def re_encrypt(self, **kwargs: object) -> dict[str, object]:
        self.calls.append(("re_encrypt", dict(kwargs)))
        self._raise_if_fault()
        blob = kwargs["CiphertextBlob"]
        source = kwargs["SourceKeyId"]
        destination = kwargs["DestinationKeyId"]
        source_context = kwargs["SourceEncryptionContext"]
        dest_context = kwargs["DestinationEncryptionContext"]
        stored = self._store.get(blob) if isinstance(blob, bytes) else None
        if (
            stored is None
            or stored[1] != source
            or stored[2] != source_context
            or source_context != dest_context
        ):
            raise _AwsError("InvalidCiphertextException")
        new_blob = os.urandom(48)
        assert isinstance(destination, str)
        assert isinstance(dest_context, dict)
        self._store[new_blob] = (stored[0], destination, dict(dest_context))
        return {"CiphertextBlob": new_blob}

    def _raise_if_fault(self) -> None:
        if self.fault is not None:
            raise self.fault


def _config() -> KmsConfig:
    return KmsConfig(key_arns={1: _ARN_1, 2: _ARN_2}, current_version=1)


def _factory(client: _FakeKms) -> Callable[[KmsConfig], _FakeKms]:
    def factory(_config: KmsConfig) -> _FakeKms:
        return client

    return factory


def _assert_safe_error(exc: BaseException) -> None:
    text = f"{exc!s} {exc!r}"
    assert _ARN_1 not in text
    assert _ARN_2 not in text
    assert _AWS_MESSAGE not in text
    assert _REQUEST_ID not in text
    assert "user-1" not in text
    assert "account-1" not in text
    assert "record-1" not in text


def test_role_classes_expose_only_their_own_operation() -> None:
    client = _FakeKms()
    wrapper = KmsKeyWrapper(_config(), _factory(client))
    unwrapper = KmsKeyUnwrapper(_config(), _factory(client))
    rewrapper = KmsKeyRewrapper(_config(), _factory(client))
    assert hasattr(wrapper, "generate_data_key")
    assert not hasattr(wrapper, "unwrap_data_key")
    assert not hasattr(wrapper, "rewrap_data_key")
    assert not hasattr(wrapper, "decrypt")
    assert hasattr(unwrapper, "unwrap_data_key")
    assert not hasattr(unwrapper, "generate_data_key")
    assert not hasattr(unwrapper, "rewrap_data_key")
    assert hasattr(rewrapper, "rewrap_data_key")
    assert not hasattr(rewrapper, "generate_data_key")
    assert not hasattr(rewrapper, "unwrap_data_key")


def test_generate_data_key_sends_key_spec_and_exact_context() -> None:
    client = _FakeKms()
    wrapper = KmsKeyWrapper(_config(), _factory(client))
    ctx = context()
    generated = wrapper.generate_data_key(ctx)
    assert generated.master_key_version == 1
    assert len(generated.plaintext_dek) == 32
    name, request = client.calls[0]
    assert name == "generate_data_key"
    assert request["KeyId"] == _ARN_1
    assert request["KeySpec"] == "AES_256"
    assert request["EncryptionContext"] == kms_encryption_context(ctx)


def test_decrypt_always_sends_explicit_key_id() -> None:
    client = _FakeKms()
    wrapper = KmsKeyWrapper(_config(), _factory(client))
    unwrapper = KmsKeyUnwrapper(_config(), _factory(client))
    generated = wrapper.generate_data_key(context())
    opened = unwrapper.unwrap_data_key(
        generated.wrapped_dek,
        generated.master_key_id,
        generated.master_key_version,
        context(),
    )
    assert opened == generated.plaintext_dek
    name, request = client.calls[1]
    assert name == "decrypt"
    assert request["KeyId"] == _ARN_1
    assert request["CiphertextBlob"] == generated.wrapped_dek
    assert request["EncryptionContext"] == kms_encryption_context(context())


def test_unknown_version_is_refused_without_a_client_call() -> None:
    client = _FakeKms()
    unwrapper = KmsKeyUnwrapper(_config(), _factory(client))
    rewrapper = KmsKeyRewrapper(_config(), _factory(client))
    with pytest.raises(DecryptionFailed) as unwrap_error:
        unwrapper.unwrap_data_key(b"blob", _ARN_1, 9, context())
    with pytest.raises(KeyServiceUnavailable) as rewrap_error:
        rewrapper.rewrap_data_key(b"blob", _ARN_1, 1, 9, context())
    assert client.calls == []
    _assert_safe_error(unwrap_error.value)
    _assert_safe_error(rewrap_error.value)


def test_wrong_plaintext_length_is_refused() -> None:
    client = _FakeKms()
    wrapper = KmsKeyWrapper(_config(), _factory(client))
    unwrapper = KmsKeyUnwrapper(_config(), _factory(client))
    generated = wrapper.generate_data_key(context())
    client.plaintext_override = b"short"
    with pytest.raises(DecryptionFailed) as caught:
        unwrapper.unwrap_data_key(
            generated.wrapped_dek,
            generated.master_key_id,
            generated.master_key_version,
            context(),
        )
    _assert_safe_error(caught.value)


@pytest.mark.parametrize(
    ("fault", "expected"),
    [
        (_AwsError("AccessDeniedException"), KeyServiceDenied),
        (_AwsError("DisabledException"), KeyServiceUnavailable),
        (_AwsError("KMSInvalidStateException"), KeyServiceUnavailable),
        (_AwsError("KeyUnavailableException"), KeyServiceUnavailable),
        (_AwsError("InvalidCiphertextException"), DecryptionFailed),
        (_AwsError("IncorrectKeyException"), DecryptionFailed),
        (_AwsError("InvalidKeyUsageException"), DecryptionFailed),
        (_AwsError("ThrottlingException"), KeyServiceUnavailable),
        (_AwsError("KMSInternalException"), KeyServiceUnavailable),
        (_AwsError("DependencyTimeoutException"), KeyServiceTimeout),
    ],
)
def test_error_mapping(fault: BaseException, expected: type[Exception]) -> None:
    client = _FakeKms()
    client.fault = fault
    wrapper = KmsKeyWrapper(_config(), _factory(client))
    with pytest.raises(expected) as caught:
        wrapper.generate_data_key(context())
    _assert_safe_error(caught.value)


@pytest.mark.parametrize(
    "name",
    ["ConnectTimeoutError", "ReadTimeoutError", "EndpointConnectionError"],
)
def test_timeout_and_connection_errors_map_to_timeout(name: str) -> None:
    fault = type(name, (_NamedError,), {})(_AWS_MESSAGE)
    client = _FakeKms()
    client.fault = fault
    wrapper = KmsKeyWrapper(_config(), _factory(client))
    with pytest.raises(KeyServiceTimeout) as caught:
        wrapper.generate_data_key(context())
    _assert_safe_error(caught.value)


def test_rewrap_sends_both_contexts() -> None:
    client = _FakeKms()
    wrapper = KmsKeyWrapper(_config(), _factory(client))
    rewrapper = KmsKeyRewrapper(_config(), _factory(client))
    unwrapper = KmsKeyUnwrapper(_config(), _factory(client))
    generated = wrapper.generate_data_key(context())
    wrapped, version = rewrapper.rewrap_data_key(
        generated.wrapped_dek,
        generated.master_key_id,
        generated.master_key_version,
        2,
        context(),
    )
    assert version == 2
    name, request = client.calls[1]
    assert name == "re_encrypt"
    expected = kms_encryption_context(context())
    assert request["SourceKeyId"] == _ARN_1
    assert request["DestinationKeyId"] == _ARN_2
    assert request["SourceEncryptionContext"] == expected
    assert request["DestinationEncryptionContext"] == expected
    opened = unwrapper.unwrap_data_key(wrapped, _ARN_2, 2, context())
    assert opened == generated.plaintext_dek


def test_config_validation_never_prints_an_arn() -> None:
    bad_cases = [
        {"key_arns": {1: _ARN_1}, "current_version": 2},
        {"key_arns": {1: ""}, "current_version": 1},
        {"key_arns": {1: "not-an-arn"}, "current_version": 1},
        {
            "key_arns": {1: "arn:aws:kms:us-east-1:000000000000:key/test-key-1"},
            "current_version": 1,
        },
    ]
    for values in bad_cases:
        with pytest.raises(InvalidKmsConfig) as caught:
            KmsConfig(**values)  # type: ignore[arg-type]
        _assert_safe_error(caught.value)
        assert "invalid kms config" in str(caught.value)


def test_encryption_context_uses_only_credential_context_fields() -> None:
    built = kms_encryption_context(context())
    assert set(built) == {
        "user_id",
        "account_id",
        "exchange_code",
        "environment",
        "record_id",
        "schema_version",
        "credential_version",
    }
    assert all(isinstance(key, str) and isinstance(value, str) for key, value in built.items())


@given(
    user_id=st.text(alphabet="abcxyz0123456789-", min_size=1, max_size=24),
    account_id=st.text(alphabet="abcxyz0123456789-", min_size=1, max_size=24),
    exchange_code=st.text(alphabet="abcxyz0123456789-", min_size=1, max_size=16),
    record_id=st.text(alphabet="abcxyz0123456789-", min_size=1, max_size=24),
    schema_version=st.integers(min_value=1, max_value=20),
    credential_version=st.integers(min_value=1, max_value=20),
    environment=st.sampled_from(list(ExchangeEnvironment)),
)
def test_any_context_maps_to_string_fields_only(
    user_id: str,
    account_id: str,
    exchange_code: str,
    record_id: str,
    schema_version: int,
    credential_version: int,
    environment: ExchangeEnvironment,
) -> None:
    ctx = CredentialContext(
        user_id=user_id,
        account_id=account_id,
        exchange_code=exchange_code,
        environment=environment,
        record_id=record_id,
        schema_version=schema_version,
        credential_version=credential_version,
    )
    built = kms_encryption_context(ctx)
    assert set(built) == {
        "user_id",
        "account_id",
        "exchange_code",
        "environment",
        "record_id",
        "schema_version",
        "credential_version",
    }
    assert all(isinstance(key, str) and isinstance(value, str) for key, value in built.items())
    assert built["user_id"] == user_id
    assert built["schema_version"] == str(schema_version)


def test_envelope_round_trip_through_fake_kms() -> None:
    client = _FakeKms()
    cipher = EnvelopeCipher(KmsKeyWrapper(_config(), _factory(client)))
    opener = EnvelopeOpener(KmsKeyUnwrapper(_config(), _factory(client)))
    sealed = cipher.seal_secret(hyperliquid_secrets(), context())
    opened = opener.open_secret(sealed, context())
    assert {key: value.get_secret_value() for key, value in opened.items()} == {
        key: value.get_secret_value() for key, value in hyperliquid_secrets().items()
    }


def test_default_client_uses_total_max_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    class _Config:
        def __init__(self, **kwargs: object) -> None:
            captured["config"] = kwargs

    fake_boto3 = types.ModuleType("boto3")

    def _client(service: str, **kwargs: object) -> object:
        captured["service"] = service
        captured["client"] = kwargs
        return object()

    fake_boto3.client = _client  # type: ignore[attr-defined]
    fake_botocore = types.ModuleType("botocore")
    fake_botocore_config = types.ModuleType("botocore.config")
    fake_botocore_config.Config = _Config  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "boto3", fake_boto3)
    monkeypatch.setitem(sys.modules, "botocore", fake_botocore)
    monkeypatch.setitem(sys.modules, "botocore.config", fake_botocore_config)

    config = KmsConfig(
        key_arns={1: _ARN_1},
        current_version=1,
        connect_timeout_s=2,
        read_timeout_s=3,
        max_attempts=2,
    )
    default_kms_client(config)
    built = captured["config"]
    assert isinstance(built, dict)
    retries = built["retries"]
    assert isinstance(retries, dict)
    assert retries["total_max_attempts"] == 2
    assert retries["mode"] == "standard"
    assert "max_attempts" not in retries
    assert built["connect_timeout"] == 2
    assert built["read_timeout"] == 3
    assert captured["service"] == "kms"


def test_importing_the_adapter_does_not_import_boto3() -> None:
    import sys

    import pluri_api.credentials.kms_key_service as module

    assert "boto3" not in sys.modules or module.default_kms_client.__module__
    source = module.__file__
    assert source is not None
    text = Path(source).read_text(encoding="utf-8")
    assert "import boto3" in text
    assert text.index("def default_kms_client") < text.index("import boto3")
