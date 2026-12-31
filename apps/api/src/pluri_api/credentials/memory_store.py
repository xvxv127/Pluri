"""In-memory credential store. TEST DOUBLE. Same rules as the Postgres store.

SIMULATED storage: nothing here is a database. The audit-failure hook exists
only so tests can prove a failed audit write returns nothing.
"""

from __future__ import annotations

import asyncio
import copy
import time
from dataclasses import dataclass
from uuid import UUID, uuid4

from pluri_api.credentials.envelope import SealedSecret
from pluri_api.credentials.store import (
    AUDIT_COUNT_CAP,
    ActiveExpiry,
    AmbiguousAccount,
    AuditCount,
    CredentialMetadata,
    RevocationExport,
    StoredCredentialForSession,
    check_list_limit,
    check_since_ms,
)
from pluri_api.credentials.store_errors import (
    AccountAlreadyConnected,
    AmbiguousActiveCredential,
    CredentialIntegrityError,
    CredentialNotFound,
    CredentialUnavailable,
    CredentialVersionMismatch,
    InjectedAuditFailure,
    InvalidCredentialTransition,
)
from pluri_api.domain.enums import AccountStatus, ExchangeEnvironment

_DETAIL = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_")
_TRANSITIONS = {
    ("PENDING", "ACTIVE"),
    ("PENDING", "INVALID"),
    ("PENDING", "REVOKED"),
    ("ACTIVE", "INVALID"),
    ("ACTIVE", "REVOKED"),
    # A later rotation task adds ACTIVE -> ROTATING and ROTATING -> REVOKED
    # together with their audit actions.
    ("INVALID", "REVOKED"),
}


@dataclass
class _Account:
    account_id: UUID
    user_id: str
    account_ref: str
    exchange_code: str
    external_account_ref: str
    environment: ExchangeEnvironment
    status: AccountStatus
    label: str | None
    created_ms: int
    updated_ms: int


@dataclass
class _Credential:
    id: UUID
    user_id: str
    account_id: UUID
    exchange_code: str
    environment: ExchangeEnvironment
    schema_name: str
    schema_version: int
    credential_version: int
    ciphertext: bytes
    nonce: bytes
    wrapped_dek: bytes | None
    master_key_id: str
    master_key_version: int
    fingerprint: str
    status: str
    agent_valid_until_ms: int | None
    created_ms: int
    updated_ms: int
    activated_ms: int | None
    last_used_ms: int | None
    revoked_ms: int | None


@dataclass
class _Audit:
    id: int
    occurred_ms: int
    actor_kind: str
    actor_id: str | None
    action: str
    user_id: str
    account_id: UUID
    credential_id: UUID | None
    detail_code: str | None


def _check_detail(detail_code: str | None) -> None:
    if detail_code is None:
        return
    if not (1 <= len(detail_code) <= 64) or any(ch not in _DETAIL for ch in detail_code):
        raise CredentialIntegrityError()


class InMemoryCredentialStore:
    """TEST DOUBLE. In-process store with the same rules as Postgres."""

    def __init__(self) -> None:
        self._accounts: dict[UUID, _Account] = {}
        self._credentials: dict[UUID, _Credential] = {}
        self._audit: list[_Audit] = []
        self._next_audit_id = 1
        self._lock = asyncio.Lock()
        self._fail_audit = False

    def arm_audit_failure(self) -> None:
        """TEST ONLY. The next audit write fails and the call returns nothing."""
        self._fail_audit = True

    def snapshot(self) -> InMemoryCredentialStore:
        """TEST ONLY. Deep copy for the in-memory restore drill."""
        clone = InMemoryCredentialStore()
        clone._accounts = copy.deepcopy(self._accounts)
        clone._credentials = copy.deepcopy(self._credentials)
        clone._audit = copy.deepcopy(self._audit)
        clone._next_audit_id = self._next_audit_id
        return clone

    def audit_rows(self) -> list[_Audit]:
        """TEST ONLY. Lets tests inspect audit columns."""
        return list(self._audit)

    def credential_row(self, credential_id: UUID) -> _Credential | None:
        """TEST ONLY."""
        return self._credentials.get(credential_id)

    def force_zero_active_for_test(self, account_id: UUID) -> None:
        """TEST ONLY. Leave the account ACTIVE and drop every ACTIVE credential."""
        account = self._accounts[account_id]
        account.status = AccountStatus.ACTIVE
        for row in self._credentials.values():
            if row.account_id == account_id and row.status == "ACTIVE":
                row.status = "INVALID"
                row.wrapped_dek = None

    def force_two_active_for_test(self, account_id: UUID) -> None:
        """TEST ONLY. Duplicate the ACTIVE row so open sees two ACTIVE credentials."""
        account = self._accounts[account_id]
        account.status = AccountStatus.ACTIVE
        active = [
            row
            for row in self._credentials.values()
            if row.account_id == account_id and row.status == "ACTIVE"
        ]
        if len(active) != 1:
            raise CredentialIntegrityError()
        clone = copy.deepcopy(active[0])
        clone.id = uuid4()
        self._credentials[clone.id] = clone

    async def create_account(
        self,
        user_id: str,
        account_ref: str,
        exchange_code: str,
        external_account_ref: str,
        environment: ExchangeEnvironment,
        label: str | None,
        now_ms: int,
    ) -> UUID:
        async with self._lock:
            for account in self._accounts.values():
                if account.user_id == user_id and account.account_ref == account_ref:
                    raise CredentialIntegrityError()
            account_id = uuid4()
            self._write_audit(
                now_ms,
                "USER",
                user_id,
                "CREATE_ACCOUNT",
                user_id,
                account_id,
                None,
                None,
            )
            self._accounts[account_id] = _Account(
                account_id=account_id,
                user_id=user_id,
                account_ref=account_ref,
                exchange_code=exchange_code,
                external_account_ref=external_account_ref,
                environment=environment,
                status=AccountStatus.DISCONNECTED,
                label=label,
                created_ms=now_ms,
                updated_ms=now_ms,
            )
            return account_id

    async def next_credential_version(self, user_id: str, account_id: UUID) -> int:
        async with self._lock:
            self._owned_account(user_id, account_id)
            versions = [
                row.credential_version
                for row in self._credentials.values()
                if row.account_id == account_id
            ]
            return 1 if not versions else max(versions) + 1

    async def put(
        self,
        user_id: str,
        account_id: UUID,
        record_id: UUID,
        sealed: SealedSecret,
        schema_name: str,
        now_ms: int,
    ) -> CredentialMetadata:
        async with self._lock:
            account = self._owned_account(user_id, account_id)
            if (
                not isinstance(schema_name, str)
                or schema_name == ""
                or len(schema_name) > 64
                or sealed.schema_version < 1
            ):
                raise CredentialIntegrityError()
            versions = [
                row.credential_version
                for row in self._credentials.values()
                if row.account_id == account_id
            ]
            expected = 1 if not versions else max(versions) + 1
            if sealed.credential_version != expected:
                raise CredentialVersionMismatch()
            if any(
                row.account_id == account_id
                and row.credential_version == sealed.credential_version
                for row in self._credentials.values()
            ):
                raise CredentialVersionMismatch()
            if any(
                row.account_id == account_id and row.status in {"PENDING", "ACTIVE"}
                for row in self._credentials.values()
            ):
                raise InvalidCredentialTransition()
            self._claim_slot(account)
            self._write_audit(
                now_ms, "USER", user_id, "CREATE", user_id, account_id, record_id, None
            )
            self._credentials[record_id] = _Credential(
                id=record_id,
                user_id=user_id,
                account_id=account_id,
                exchange_code=account.exchange_code,
                environment=account.environment,
                schema_name=schema_name,
                schema_version=sealed.schema_version,
                credential_version=sealed.credential_version,
                ciphertext=sealed.ciphertext,
                nonce=sealed.nonce,
                wrapped_dek=sealed.wrapped_dek,
                master_key_id=sealed.master_key_id,
                master_key_version=sealed.master_key_version,
                fingerprint=sealed.fingerprint,
                status="PENDING",
                agent_valid_until_ms=None,
                created_ms=now_ms,
                updated_ms=now_ms,
                activated_ms=None,
                last_used_ms=None,
                revoked_ms=None,
            )
            account.status = AccountStatus.CONNECTING
            account.updated_ms = now_ms
            return self._metadata(account, self._credentials[record_id])

    async def revoke(
        self,
        user_id: str,
        credential_id: UUID,
        now_ms: int,
        actor_kind: str,
        actor_id: str | None,
    ) -> None:
        async with self._lock:
            row = self._credentials.get(credential_id)
            if row is None or row.user_id != user_id:
                raise CredentialNotFound()
            self._write_audit(
                now_ms,
                actor_kind,
                actor_id,
                "REVOKE",
                user_id,
                row.account_id,
                credential_id,
                None,
            )
            self._transition(row, "REVOKED", now_ms, destroy=True, revoked=True)
            account = self._accounts[row.account_id]
            account.status = AccountStatus.DISCONNECTED
            account.updated_ms = now_ms

    async def list_metadata(self, user_id: str) -> list[CredentialMetadata]:
        async with self._lock:
            found: list[CredentialMetadata] = []
            for account in self._accounts.values():
                if account.user_id != user_id:
                    continue
                current = self._current_credential(account.account_id)
                found.append(self._metadata(account, current))
            return found

    async def get_pending(self, credential_id: UUID) -> StoredCredentialForSession:
        async with self._lock:
            row = self._credentials.get(credential_id)
            if row is None or row.status != "PENDING" or row.wrapped_dek is None:
                raise CredentialNotFound()
            self._write_audit(
                _now_ms(),
                "WORKER",
                None,
                "SESSION_OPEN",
                row.user_id,
                row.account_id,
                credential_id,
                None,
            )
            return self._session_view(row)

    async def activate(
        self, credential_id: UUID, agent_valid_until_ms: int | None, now_ms: int
    ) -> None:
        async with self._lock:
            row = self._credentials.get(credential_id)
            if row is None:
                raise CredentialNotFound()
            if any(
                other.account_id == row.account_id
                and other.status == "ACTIVE"
                and other.id != row.id
                for other in self._credentials.values()
            ):
                raise InvalidCredentialTransition()
            self._write_audit(
                now_ms,
                "WORKER",
                None,
                "ACTIVATE",
                row.user_id,
                row.account_id,
                credential_id,
                None,
            )
            self._transition(row, "ACTIVE", now_ms, destroy=False, revoked=False)
            row.activated_ms = now_ms
            row.agent_valid_until_ms = agent_valid_until_ms
            account = self._accounts[row.account_id]
            account.status = AccountStatus.ACTIVE
            account.updated_ms = now_ms

    async def invalidate(self, credential_id: UUID, reason_code: str, now_ms: int) -> None:
        async with self._lock:
            _check_detail(reason_code)
            row = self._credentials.get(credential_id)
            if row is None:
                raise CredentialNotFound()
            was_active = row.status == "ACTIVE"
            self._write_audit(
                now_ms,
                "WORKER",
                None,
                "INVALIDATE",
                row.user_id,
                row.account_id,
                credential_id,
                reason_code,
            )
            self._transition(row, "INVALID", now_ms, destroy=True, revoked=False)
            account = self._accounts[row.account_id]
            account.status = (
                AccountStatus.AUTH_FAILED if was_active else AccountStatus.DISCONNECTED
            )
            account.updated_ms = now_ms

    async def expire_pending(self, now_ms: int, max_age_ms: int) -> int:
        async with self._lock:
            count = 0
            for row in list(self._credentials.values()):
                if row.status != "PENDING":
                    continue
                if now_ms - row.created_ms <= max_age_ms:
                    continue
                self._write_audit(
                    now_ms,
                    "SYSTEM",
                    None,
                    "EXPIRE_PENDING",
                    row.user_id,
                    row.account_id,
                    row.id,
                    "PENDING_EXPIRED",
                )
                self._transition(row, "INVALID", now_ms, destroy=True, revoked=False)
                account = self._accounts[row.account_id]
                account.status = AccountStatus.DISCONNECTED
                account.updated_ms = now_ms
                count += 1
            return count

    async def list_pending_ids(self, limit: int) -> list[UUID]:
        check_list_limit(limit)
        async with self._lock:
            rows = [
                row
                for row in self._credentials.values()
                if row.status == "PENDING" and row.wrapped_dek is not None
            ]
            rows.sort(key=lambda item: (item.created_ms, str(item.id)))
            return [row.id for row in rows[:limit]]

    async def list_active_expiries(self, limit: int) -> list[ActiveExpiry]:
        check_list_limit(limit)
        async with self._lock:
            rows = [
                row for row in self._credentials.values() if row.status == "ACTIVE"
            ]
            rows.sort(
                key=lambda item: (
                    item.agent_valid_until_ms is None,
                    item.agent_valid_until_ms or 0,
                    str(item.id),
                )
            )
            return [
                ActiveExpiry(
                    credential_id=row.id,
                    account_id=row.account_id,
                    user_id=row.user_id,
                    agent_valid_until_ms=row.agent_valid_until_ms,
                )
                for row in rows[:limit]
            ]

    async def audit_counts(self, since_ms: int) -> list[AuditCount]:
        check_since_ms(since_ms)
        async with self._lock:
            grouped: dict[tuple[str, str, UUID, str], int] = {}
            for row in self._audit:
                if row.occurred_ms < since_ms:
                    continue
                key = (row.actor_kind, row.action, row.account_id, row.user_id)
                grouped[key] = grouped.get(key, 0) + 1
            items = [
                AuditCount(
                    actor_kind=actor_kind,
                    action=action,
                    account_id=account_id,
                    user_id=user_id,
                    count=count,
                )
                for (actor_kind, action, account_id, user_id), count in grouped.items()
            ]
            items.sort(
                key=lambda item: (
                    item.actor_kind,
                    item.action,
                    str(item.account_id),
                    item.user_id,
                )
            )
            return items[:AUDIT_COUNT_CAP]

    async def list_ambiguous_accounts(self, limit: int) -> list[AmbiguousAccount]:
        check_list_limit(limit)
        async with self._lock:
            found: list[AmbiguousAccount] = []
            for account in self._accounts.values():
                if account.status is not AccountStatus.ACTIVE:
                    continue
                active = sum(
                    1
                    for row in self._credentials.values()
                    if row.account_id == account.account_id and row.status == "ACTIVE"
                )
                if active == 1:
                    continue
                found.append(
                    AmbiguousAccount(
                        account_id=account.account_id,
                        user_id=account.user_id,
                        active_credential_count=active,
                    )
                )
            found.sort(key=lambda item: str(item.account_id))
            return found[:limit]

    async def open_for_session(
        self,
        user_id: str,
        account_ref: str,
        exchange_code: str,
        now_ms: int,
        allowed_environments: frozenset[ExchangeEnvironment],
    ) -> StoredCredentialForSession:
        async with self._lock:
            account = self._account_by_ref(user_id, account_ref, exchange_code)
            if account is None or account.user_id != user_id:
                raise CredentialNotFound()
            if account.environment not in allowed_environments:
                raise CredentialUnavailable()
            if account.status is not AccountStatus.ACTIVE:
                raise CredentialUnavailable()
            active = [
                row
                for row in self._credentials.values()
                if row.account_id == account.account_id and row.status == "ACTIVE"
            ]
            if len(active) != 1:
                raise AmbiguousActiveCredential()
            if active[0].wrapped_dek is None:
                raise CredentialUnavailable()
            row = active[0]
            self._write_audit(
                now_ms,
                "WORKER",
                None,
                "SESSION_OPEN",
                user_id,
                account.account_id,
                row.id,
                None,
            )
            row.last_used_ms = now_ms
            row.updated_ms = now_ms
            return self._session_view(row)

    async def export_revocations(
        self, after_audit_id: int, limit: int
    ) -> list[RevocationExport]:
        async with self._lock:
            found: list[RevocationExport] = []
            for row in self._audit:
                if row.id <= after_audit_id:
                    continue
                if row.action not in {"REVOKE", "REAPPLY_REVOKE"}:
                    continue
                if row.credential_id is None:
                    continue
                found.append(
                    RevocationExport(
                        audit_id=row.id,
                        credential_id=row.credential_id,
                        action=row.action,
                    )
                )
                if len(found) >= limit:
                    break
            return found

    async def reapply_revocations(self, credential_ids: list[UUID], now_ms: int) -> int:
        async with self._lock:
            count = 0
            for credential_id in credential_ids:
                row = self._credentials.get(credential_id)
                if row is None or row.status == "REVOKED":
                    continue
                self._write_audit(
                    now_ms,
                    "SYSTEM",
                    None,
                    "REAPPLY_REVOKE",
                    row.user_id,
                    row.account_id,
                    credential_id,
                    None,
                )
                self._transition(row, "REVOKED", now_ms, destroy=True, revoked=True)
                account = self._accounts[row.account_id]
                account.status = AccountStatus.DISCONNECTED
                account.updated_ms = now_ms
                count += 1
            return count

    def _write_audit(
        self,
        now_ms: int,
        actor_kind: str,
        actor_id: str | None,
        action: str,
        user_id: str,
        account_id: UUID,
        credential_id: UUID | None,
        detail_code: str | None,
    ) -> None:
        if self._fail_audit:
            self._fail_audit = False
            raise InjectedAuditFailure()
        _check_detail(detail_code)
        self._audit.append(
            _Audit(
                id=self._next_audit_id,
                occurred_ms=now_ms,
                actor_kind=actor_kind,
                actor_id=actor_id,
                action=action,
                user_id=user_id,
                account_id=account_id,
                credential_id=credential_id,
                detail_code=detail_code,
            )
        )
        self._next_audit_id += 1

    def _owned_account(self, user_id: str, account_id: UUID) -> _Account:
        account = self._accounts.get(account_id)
        if account is None or account.user_id != user_id:
            raise CredentialNotFound()
        return account

    def _account_by_ref(
        self, user_id: str, account_ref: str, exchange_code: str
    ) -> _Account | None:
        for account in self._accounts.values():
            if (
                account.user_id == user_id
                and account.account_ref == account_ref
                and account.exchange_code == exchange_code
            ):
                return account
        return None

    def _claim_slot(self, account: _Account) -> None:
        for other in self._accounts.values():
            if other.account_id == account.account_id:
                continue
            if other.status is AccountStatus.DISCONNECTED:
                continue
            if (
                other.exchange_code == account.exchange_code
                and other.external_account_ref == account.external_account_ref
            ):
                raise AccountAlreadyConnected()

    def _transition(
        self,
        row: _Credential,
        new_status: str,
        now_ms: int,
        *,
        destroy: bool,
        revoked: bool,
    ) -> None:
        if (row.status, new_status) not in _TRANSITIONS:
            raise InvalidCredentialTransition()
        row.status = new_status
        row.updated_ms = now_ms
        if destroy:
            row.wrapped_dek = None
        if revoked:
            row.revoked_ms = now_ms

    def _current_credential(self, account_id: UUID) -> _Credential | None:
        rows = [row for row in self._credentials.values() if row.account_id == account_id]
        if not rows:
            return None
        rows.sort(key=lambda item: item.created_ms)
        return rows[-1]

    def _metadata(
        self, account: _Account, credential: _Credential | None
    ) -> CredentialMetadata:
        return CredentialMetadata(
            account_id=account.account_id,
            account_ref=account.account_ref,
            exchange_code=account.exchange_code,
            environment=account.environment,
            account_status=account.status,
            label=account.label,
            credential_id=None if credential is None else credential.id,
            credential_status=None if credential is None else credential.status,
            fingerprint=None if credential is None else credential.fingerprint,
            agent_valid_until_ms=(
                None if credential is None else credential.agent_valid_until_ms
            ),
        )

    def _session_view(self, row: _Credential) -> StoredCredentialForSession:
        if row.wrapped_dek is None:
            raise CredentialUnavailable()
        sealed = SealedSecret(
            ciphertext=row.ciphertext,
            nonce=row.nonce,
            wrapped_dek=row.wrapped_dek,
            master_key_id=row.master_key_id,
            master_key_version=row.master_key_version,
            fingerprint=row.fingerprint,
            schema_version=row.schema_version,
            credential_version=row.credential_version,
        )
        account = self._accounts[row.account_id]
        return StoredCredentialForSession(
            sealed=sealed,
            user_id=row.user_id,
            account_id=row.account_id,
            account_ref=account.account_ref,
            external_account_ref=account.external_account_ref,
            exchange_code=row.exchange_code,
            environment=row.environment,
            record_id=row.id,
            schema_name=row.schema_name,
            schema_version=row.schema_version,
            credential_version=row.credential_version,
            agent_valid_until_ms=row.agent_valid_until_ms,
        )


def _now_ms() -> int:
    return time.time_ns() // 1_000_000
