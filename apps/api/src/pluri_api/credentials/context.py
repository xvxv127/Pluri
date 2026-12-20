"""Credential context bound into associated data. Repr never shows field values."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from pluri_api.credentials.errors import InvalidContext
from pluri_api.domain.enums import ExchangeEnvironment

_AAD_PREFIX = b"pluri.credentials.aad"
_AAD_FORMAT_VERSION = 1
_MAX_FIELD_BYTES = 4096


def _require_non_empty_str(value: object) -> str:
    if not isinstance(value, str) or value == "":
        raise InvalidContext()
    encoded = value.encode("utf-8")
    if len(encoded) > _MAX_FIELD_BYTES:
        raise InvalidContext()
    return value


def _require_positive_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise InvalidContext()
    return value


def _length_prefix(payload: bytes) -> bytes:
    if len(payload) > 0xFFFFFFFF:
        raise InvalidContext()
    return len(payload).to_bytes(4, "big") + payload


@dataclass(frozen=True)
class CredentialContext:
    """Seven fields bound into every ciphertext and every wrapped data key."""

    user_id: str
    account_id: str
    exchange_code: str
    environment: ExchangeEnvironment
    record_id: str
    schema_version: int
    credential_version: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "user_id", _require_non_empty_str(self.user_id))
        object.__setattr__(self, "account_id", _require_non_empty_str(self.account_id))
        object.__setattr__(self, "exchange_code", _require_non_empty_str(self.exchange_code))
        if not isinstance(self.environment, ExchangeEnvironment):
            raise InvalidContext()
        object.__setattr__(self, "record_id", _require_non_empty_str(self.record_id))
        object.__setattr__(self, "schema_version", _require_positive_int(self.schema_version))
        object.__setattr__(
            self, "credential_version", _require_positive_int(self.credential_version)
        )

    def to_aad(self) -> bytes:
        """Canonical associated data. Length prefixes stop field-boundary collisions."""

        parts = (
            self.user_id.encode("utf-8"),
            self.account_id.encode("utf-8"),
            self.exchange_code.encode("utf-8"),
            self.environment.value.encode("utf-8"),
            self.record_id.encode("utf-8"),
            str(self.schema_version).encode("ascii"),
            str(self.credential_version).encode("ascii"),
        )
        out = bytearray(_AAD_PREFIX)
        out.append(_AAD_FORMAT_VERSION)
        for part in parts:
            out.extend(_length_prefix(part))
        return bytes(out)

    def __repr__(self) -> str:
        return "CredentialContext()"

    def __str__(self) -> str:
        return "CredentialContext()"


def context_for_record(
    user_id: str,
    account_id: UUID | str,
    exchange_code: str,
    environment: ExchangeEnvironment,
    record_id: UUID | str,
    schema_version: int,
    credential_version: int,
) -> CredentialContext:
    """Build the sealing and opening context for one stored record.

    UUIDs are converted with str(), the same form the session provider uses.
    C5 must build its sealing context through this helper so both sides use
    identical string forms.
    """
    return CredentialContext(
        user_id=user_id,
        account_id=str(account_id),
        exchange_code=exchange_code,
        environment=environment,
        record_id=str(record_id),
        schema_version=schema_version,
        credential_version=credential_version,
    )
