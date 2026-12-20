"""AWS KMS key-service adapter. One class per role. No production wiring.

boto3 is imported only inside the real-client factory, so importing this
module never requires boto3. Credentials come only from the standard AWS
provider chain. This module never accepts access keys and never logs ARNs,
ids, contexts, payloads, or AWS messages.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType

from pluri_api.credentials.context import CredentialContext
from pluri_api.credentials.crypto import KEY_LENGTH
from pluri_api.credentials.errors import (
    DecryptionFailed,
    InvalidContext,
    KeyServiceDenied,
    KeyServiceTimeout,
    KeyServiceUnavailable,
)
from pluri_api.credentials.key_service import GeneratedDataKey

ClientFactory = Callable[["KmsConfig"], object]

_ARN_PREFIX = "arn:aws:kms:"
_CONTEXT_FIELDS = (
    "user_id",
    "account_id",
    "exchange_code",
    "environment",
    "record_id",
    "schema_version",
    "credential_version",
)
_DENIED_CODES = frozenset({"AccessDeniedException"})
_UNAVAILABLE_KEY_CODES = frozenset(
    {
        "DisabledException",
        "KMSInvalidStateException",
        "KeyUnavailableException",
    }
)
_DECRYPT_FAIL_CODES = frozenset(
    {
        "InvalidCiphertextException",
        "IncorrectKeyException",
        "InvalidKeyUsageException",
    }
)
_TIMEOUT_CODES = frozenset({"DependencyTimeoutException"})
_TIMEOUT_NAMES = frozenset(
    {
        "ConnectTimeoutError",
        "ReadTimeoutError",
        "ConnectionClosedError",
        "EndpointConnectionError",
        "ConnectionError",
        "TimeoutError",
    }
)


class InvalidKmsConfig(ValueError):
    """Config is unusable. The message never contains an ARN."""

    def __init__(self) -> None:
        super().__init__("invalid kms config")


@dataclass(frozen=True, kw_only=True)
class KmsConfig:
    """Version-to-ARN table and timeouts. Invalid values raise InvalidKmsConfig."""

    region: str = "eu-central-1"
    key_arns: Mapping[int, str]
    current_version: int
    connect_timeout_s: float = 2
    read_timeout_s: float = 3
    # total attempts including the first call; default 2 = one retry
    max_attempts: int = 2

    def __post_init__(self) -> None:
        if not isinstance(self.region, str) or self.region == "":
            raise InvalidKmsConfig()
        if isinstance(self.current_version, bool) or not isinstance(self.current_version, int):
            raise InvalidKmsConfig()
        if not isinstance(self.key_arns, Mapping) or self.key_arns == {}:
            raise InvalidKmsConfig()
        cleaned: dict[int, str] = {}
        for version, arn in self.key_arns.items():
            if isinstance(version, bool) or not isinstance(version, int) or version < 1:
                raise InvalidKmsConfig()
            if not isinstance(arn, str) or arn == "" or not arn.startswith(_ARN_PREFIX):
                raise InvalidKmsConfig()
            if _arn_region(arn) != self.region:
                raise InvalidKmsConfig()
            cleaned[version] = arn
        if self.current_version not in cleaned:
            raise InvalidKmsConfig()
        if not _positive_number(self.connect_timeout_s) or not _positive_number(
            self.read_timeout_s
        ):
            raise InvalidKmsConfig()
        if (
            isinstance(self.max_attempts, bool)
            or not isinstance(self.max_attempts, int)
            or self.max_attempts < 1
        ):
            raise InvalidKmsConfig()
        object.__setattr__(self, "key_arns", MappingProxyType(cleaned))

    def arn_for(self, version: int) -> str | None:
        if isinstance(version, bool) or not isinstance(version, int):
            return None
        return self.key_arns.get(version)


def kms_encryption_context(context: CredentialContext) -> dict[str, str]:
    """Build the KMS EncryptionContext from CredentialContext fields only.

    CloudTrail logs EncryptionContext in clear text. This dict holds ids and
    names only. It never holds secret material.
    """
    if not isinstance(context, CredentialContext):
        raise InvalidContext()
    built = {
        "user_id": context.user_id,
        "account_id": context.account_id,
        "exchange_code": context.exchange_code,
        "environment": context.environment.value,
        "record_id": context.record_id,
        "schema_version": str(context.schema_version),
        "credential_version": str(context.credential_version),
    }
    if set(built) != set(_CONTEXT_FIELDS):
        raise InvalidContext()
    return built


def default_kms_client(config: KmsConfig) -> object:
    """Create a real KMS client. boto3 is imported only here."""
    import boto3
    from botocore.config import Config

    return boto3.client(
        "kms",
        region_name=config.region,
        config=Config(
            connect_timeout=config.connect_timeout_s,
            read_timeout=config.read_timeout_s,
            retries={"total_max_attempts": config.max_attempts, "mode": "standard"},
        ),
    )


class KmsKeyWrapper:
    """API role. Generate and wrap only. There is no decrypt method."""

    def __init__(
        self,
        config: KmsConfig,
        client_factory: ClientFactory | None = None,
    ) -> None:
        self._config = config
        factory = default_kms_client if client_factory is None else client_factory
        self._client = factory(config)

    def generate_data_key(self, context: CredentialContext) -> GeneratedDataKey:
        encryption_context = kms_encryption_context(context)
        key_arn = self._config.arn_for(self._config.current_version)
        if key_arn is None:
            raise KeyServiceUnavailable()
        try:
            response = self._client.generate_data_key(  # type: ignore[attr-defined]
                KeyId=key_arn,
                KeySpec="AES_256",
                EncryptionContext=encryption_context,
            )
        except Exception as exc:
            raise _map_kms_error(exc) from None
        plaintext = _require_bytes(response, "Plaintext")
        wrapped = _require_bytes(response, "CiphertextBlob")
        if len(plaintext) != KEY_LENGTH:
            raise DecryptionFailed()
        return GeneratedDataKey(
            plaintext_dek=plaintext,
            wrapped_dek=wrapped,
            master_key_id=key_arn,
            master_key_version=self._config.current_version,
        )

    def __repr__(self) -> str:
        return "KmsKeyWrapper()"

    def __str__(self) -> str:
        return "KmsKeyWrapper()"


class KmsKeyUnwrapper:
    """WORKER role. Unwrap only. Decrypt always sends an explicit KeyId."""

    def __init__(
        self,
        config: KmsConfig,
        client_factory: ClientFactory | None = None,
    ) -> None:
        self._config = config
        factory = default_kms_client if client_factory is None else client_factory
        self._client = factory(config)

    def unwrap_data_key(
        self,
        wrapped_dek: bytes,
        master_key_id: str,
        master_key_version: int,
        context: CredentialContext,
    ) -> bytes:
        encryption_context = kms_encryption_context(context)
        key_arn = self._config.arn_for(master_key_version)
        if key_arn is None or master_key_id != key_arn:
            raise DecryptionFailed()
        if not isinstance(wrapped_dek, (bytes, bytearray)) or wrapped_dek == b"":
            raise DecryptionFailed()
        try:
            response = self._client.decrypt(  # type: ignore[attr-defined]
                CiphertextBlob=bytes(wrapped_dek),
                EncryptionContext=encryption_context,
                KeyId=key_arn,
            )
        except Exception as exc:
            raise _map_kms_error(exc) from None
        plaintext = _require_bytes(response, "Plaintext")
        if len(plaintext) != KEY_LENGTH:
            raise DecryptionFailed()
        return plaintext

    def __repr__(self) -> str:
        return "KmsKeyUnwrapper()"

    def __str__(self) -> str:
        return "KmsKeyUnwrapper()"


class KmsKeyRewrapper:
    """ROTATION role. Re-wrap inside KMS. There is no generate or decrypt method."""

    def __init__(
        self,
        config: KmsConfig,
        client_factory: ClientFactory | None = None,
    ) -> None:
        self._config = config
        factory = default_kms_client if client_factory is None else client_factory
        self._client = factory(config)

    def rewrap_data_key(
        self,
        wrapped_dek: bytes,
        master_key_id: str,
        master_key_version: int,
        new_master_key_version: int,
        context: CredentialContext,
    ) -> tuple[bytes, int]:
        encryption_context = kms_encryption_context(context)
        source_arn = self._config.arn_for(master_key_version)
        destination_arn = self._config.arn_for(new_master_key_version)
        if source_arn is None or destination_arn is None or master_key_id != source_arn:
            raise KeyServiceUnavailable()
        if not isinstance(wrapped_dek, (bytes, bytearray)) or wrapped_dek == b"":
            raise DecryptionFailed()
        try:
            response = self._client.re_encrypt(  # type: ignore[attr-defined]
                CiphertextBlob=bytes(wrapped_dek),
                SourceKeyId=source_arn,
                DestinationKeyId=destination_arn,
                SourceEncryptionContext=encryption_context,
                DestinationEncryptionContext=encryption_context,
            )
        except Exception as exc:
            raise _map_kms_error(exc) from None
        wrapped = _require_bytes(response, "CiphertextBlob")
        return wrapped, new_master_key_version

    def __repr__(self) -> str:
        return "KmsKeyRewrapper()"

    def __str__(self) -> str:
        return "KmsKeyRewrapper()"


def _arn_region(arn: str) -> str | None:
    parts = arn.split(":")
    if len(parts) < 6:
        return None
    if parts[0] != "arn" or parts[1] != "aws" or parts[2] != "kms":
        return None
    if parts[3] == "":
        return None
    return parts[3]


def _positive_number(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    return value > 0


def _require_bytes(response: object, field: str) -> bytes:
    if not isinstance(response, dict):
        raise KeyServiceUnavailable()
    value = response.get(field)
    if not isinstance(value, (bytes, bytearray)) or value == b"":
        raise KeyServiceUnavailable()
    return bytes(value)


def _error_code(exc: BaseException) -> str | None:
    response = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return None
    error = response.get("Error")
    if not isinstance(error, dict):
        return None
    code = error.get("Code")
    if not isinstance(code, str) or code == "":
        return None
    return code


def _map_kms_error(exc: BaseException) -> Exception:
    name = type(exc).__name__
    if name in _TIMEOUT_NAMES or isinstance(exc, TimeoutError | ConnectionError):
        return KeyServiceTimeout()
    code = _error_code(exc)
    if code in _TIMEOUT_CODES:
        return KeyServiceTimeout()
    if code in _DENIED_CODES:
        return KeyServiceDenied()
    if code in _UNAVAILABLE_KEY_CODES:
        return KeyServiceUnavailable()
    if code in _DECRYPT_FAIL_CODES:
        return DecryptionFailed()
    return KeyServiceUnavailable()
