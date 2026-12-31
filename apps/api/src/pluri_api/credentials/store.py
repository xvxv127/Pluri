"""Credential store protocols and metadata types. The store never decrypts."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from pluri_api.credentials.envelope import SealedSecret
from pluri_api.domain.enums import AccountStatus, ExchangeEnvironment


@dataclass(frozen=True)
class CredentialMetadata:
    """Public metadata only. No ciphertext, nonce, wrapped key, or master address."""

    account_id: UUID
    account_ref: str
    exchange_code: str
    environment: ExchangeEnvironment
    account_status: AccountStatus
    label: str | None
    credential_id: UUID | None
    credential_status: str | None
    fingerprint: str | None
    agent_valid_until_ms: int | None

    def __repr__(self) -> str:
        return "CredentialMetadata()"

    def __str__(self) -> str:
        return "CredentialMetadata()"


@dataclass(frozen=True)
class StoredCredentialForSession:
    """Ciphertext material for one session. Repr hides bytes and ids."""

    sealed: SealedSecret
    user_id: str
    account_id: UUID
    account_ref: str
    external_account_ref: str
    exchange_code: str
    environment: ExchangeEnvironment
    record_id: UUID
    schema_name: str
    schema_version: int
    credential_version: int
    agent_valid_until_ms: int | None

    def __repr__(self) -> str:
        return "StoredCredentialForSession()"

    def __str__(self) -> str:
        return "StoredCredentialForSession()"


@dataclass(frozen=True)
class RevocationExport:
    audit_id: int
    credential_id: UUID
    action: str

    def __repr__(self) -> str:
        return "RevocationExport()"


_LIST_LIMIT_MAX = 500


def check_list_limit(limit: int) -> None:
    """Reject a list limit outside 1..500. The message never carries a value."""
    if (
        isinstance(limit, bool)
        or not isinstance(limit, int)
        or limit < 1
        or limit > _LIST_LIMIT_MAX
    ):
        raise ValueError("limit must be between 1 and 500")


@dataclass(frozen=True)
class ActiveExpiry:
    """ACTIVE credential expiry metadata. No secrets, addresses, or ciphertext."""

    credential_id: UUID
    account_id: UUID
    user_id: str
    agent_valid_until_ms: int | None

    def __repr__(self) -> str:
        return "ActiveExpiry()"

    def __str__(self) -> str:
        return "ActiveExpiry()"


AUDIT_COUNT_CAP = 5000


def check_since_ms(since_ms: int) -> None:
    """Reject a negative audit window start. The message never carries a value."""
    if isinstance(since_ms, bool) or not isinstance(since_ms, int) or since_ms < 0:
        raise ValueError("since_ms must be a non-negative whole number")


@dataclass(frozen=True)
class AuditCount:
    """One audit aggregate. Counts only. Repr and str never show ids."""

    actor_kind: str
    action: str
    account_id: UUID
    user_id: str
    count: int

    def __repr__(self) -> str:
        return "AuditCount()"

    def __str__(self) -> str:
        return "AuditCount()"


@dataclass(frozen=True)
class AmbiguousAccount:
    """An ACTIVE account whose ACTIVE credential count is not one."""

    account_id: UUID
    user_id: str
    active_credential_count: int

    def __repr__(self) -> str:
        return "AmbiguousAccount()"

    def __str__(self) -> str:
        return "AmbiguousAccount()"


class CredentialWriterStore(Protocol):
    """What the public API may use. No session open and no activate."""

    async def create_account(
        self,
        user_id: str,
        account_ref: str,
        exchange_code: str,
        external_account_ref: str,
        environment: ExchangeEnvironment,
        label: str | None,
        now_ms: int,
    ) -> UUID: ...

    async def next_credential_version(self, user_id: str, account_id: UUID) -> int: ...

    async def put(
        self,
        user_id: str,
        account_id: UUID,
        record_id: UUID,
        sealed: SealedSecret,
        schema_name: str,
        now_ms: int,
    ) -> CredentialMetadata: ...

    async def revoke(
        self,
        user_id: str,
        credential_id: UUID,
        now_ms: int,
        actor_kind: str,
        actor_id: str | None,
    ) -> None: ...

    async def list_metadata(self, user_id: str) -> list[CredentialMetadata]: ...


class CredentialWorkerStore(Protocol):
    """What the trading worker may use."""

    async def get_pending(self, credential_id: UUID) -> StoredCredentialForSession: ...

    async def activate(
        self, credential_id: UUID, agent_valid_until_ms: int | None, now_ms: int
    ) -> None: ...

    async def invalidate(
        self, credential_id: UUID, reason_code: str, now_ms: int
    ) -> None: ...

    async def expire_pending(self, now_ms: int, max_age_ms: int) -> int: ...

    async def list_pending_ids(self, limit: int) -> list[UUID]: ...

    async def list_active_expiries(self, limit: int) -> list[ActiveExpiry]: ...

    async def audit_counts(self, since_ms: int) -> list[AuditCount]: ...

    async def list_ambiguous_accounts(self, limit: int) -> list[AmbiguousAccount]: ...

    async def open_for_session(
        self,
        user_id: str,
        account_ref: str,
        exchange_code: str,
        now_ms: int,
        allowed_environments: frozenset[ExchangeEnvironment],
    ) -> StoredCredentialForSession: ...

    async def export_revocations(
        self, after_audit_id: int, limit: int
    ) -> list[RevocationExport]: ...

    async def reapply_revocations(self, credential_ids: list[UUID], now_ms: int) -> int: ...
