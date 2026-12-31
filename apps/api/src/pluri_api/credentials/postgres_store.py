"""Postgres credential store. Each call uses one explicit transaction.

The store never decrypts and never imports a key service. Sealed fields are
opaque bytes. Errors carry class names only.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Any
from uuid import UUID, uuid4

import psycopg
from psycopg import AsyncConnection
from psycopg.errors import (
    DeadlockDetected,
    LockNotAvailable,
    QueryCanceled,
    SerializationFailure,
    UniqueViolation,
)
from psycopg.rows import dict_row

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
    CredentialStorageBusy,
    CredentialStoreError,
    CredentialUnavailable,
    CredentialVersionMismatch,
    InvalidCredentialTransition,
)
from pluri_api.domain.enums import AccountStatus, ExchangeEnvironment

ConnectFactory = Callable[[], AbstractAsyncContextManager[AsyncConnection]]

_BUSY = (
    LockNotAvailable,
    QueryCanceled,
    DeadlockDetected,
    SerializationFailure,
    psycopg.OperationalError,
    psycopg.InterfaceError,
)


class PostgresCredentialStore:
    """Postgres credential store. The connect factory matches the engine store."""

    def __init__(
        self,
        connect: ConnectFactory,
        *,
        lock_timeout_s: int = 5,
        statement_timeout_s: int = 15,
    ) -> None:
        self._connect = connect
        self._lock_timeout_s = lock_timeout_s
        self._statement_timeout_s = statement_timeout_s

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
        account_id = uuid4()

        async def _create(conn: AsyncConnection) -> UUID:
            await conn.execute(
                """
                INSERT INTO exchange_accounts (
                    account_id, user_id, account_ref, exchange_code,
                    external_account_ref, environment, status, label,
                    created_ms, updated_ms
                ) VALUES (%s, %s, %s, %s, %s, %s, 'DISCONNECTED', %s, %s, %s)
                """,
                (
                    account_id,
                    user_id,
                    account_ref,
                    exchange_code,
                    external_account_ref,
                    environment.value,
                    label,
                    now_ms,
                    now_ms,
                ),
            )
            await self._audit(
                conn,
                now_ms,
                "USER",
                user_id,
                "CREATE_ACCOUNT",
                user_id,
                account_id,
                None,
                None,
            )
            return account_id

        return await self._run(_create)

    async def next_credential_version(self, user_id: str, account_id: UUID) -> int:
        async def _next(conn: AsyncConnection) -> int:
            await self._lock_owned_account(conn, user_id, account_id)
            result = await conn.execute(
                """
                SELECT COALESCE(MAX(credential_version), 0) + 1 AS next_version
                  FROM exchange_credentials
                 WHERE account_id = %s
                """,
                (account_id,),
            )
            row = await result.fetchone()
            if row is None:
                raise CredentialIntegrityError()
            return int(row["next_version"])

        return await self._run(_next)

    async def put(
        self,
        user_id: str,
        account_id: UUID,
        record_id: UUID,
        sealed: SealedSecret,
        schema_name: str,
        now_ms: int,
    ) -> CredentialMetadata:
        async def _put(conn: AsyncConnection) -> CredentialMetadata:
            account = await self._lock_owned_account(conn, user_id, account_id)
            if (
                not isinstance(schema_name, str)
                or schema_name == ""
                or len(schema_name) > 64
                or sealed.schema_version < 1
            ):
                raise CredentialIntegrityError()
            version_row = await conn.execute(
                """
                SELECT COALESCE(MAX(credential_version), 0) + 1 AS next_version
                  FROM exchange_credentials
                 WHERE account_id = %s
                """,
                (account_id,),
            )
            expected = await version_row.fetchone()
            if expected is None or sealed.credential_version != int(expected["next_version"]):
                raise CredentialVersionMismatch()
            existing = await conn.execute(
                """
                SELECT 1 FROM exchange_credentials
                WHERE account_id = %s AND status IN ('PENDING', 'ACTIVE')
                """,
                (account_id,),
            )
            if await existing.fetchone() is not None:
                raise InvalidCredentialTransition()
            await self._claim_slot(conn, account)
            await conn.execute(
                """
                INSERT INTO exchange_credentials (
                    id, user_id, account_id, exchange_code, environment,
                    schema_name, schema_version, credential_version,
                    ciphertext, nonce, wrapped_dek, master_key_id,
                    master_key_version, fingerprint, status, created_ms, updated_ms
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    'PENDING', %s, %s
                )
                """,
                (
                    record_id,
                    user_id,
                    account_id,
                    account["exchange_code"],
                    account["environment"],
                    schema_name,
                    sealed.schema_version,
                    sealed.credential_version,
                    sealed.ciphertext,
                    sealed.nonce,
                    sealed.wrapped_dek,
                    sealed.master_key_id,
                    sealed.master_key_version,
                    sealed.fingerprint,
                    now_ms,
                    now_ms,
                ),
            )
            await conn.execute(
                """
                UPDATE exchange_accounts
                   SET status = 'CONNECTING', updated_ms = %s
                 WHERE account_id = %s
                """,
                (now_ms, account_id),
            )
            await self._audit(
                conn, now_ms, "USER", user_id, "CREATE", user_id, account_id, record_id, None
            )
            return await self._metadata_for(conn, account_id)

        return await self._run(_put)

    async def revoke(
        self,
        user_id: str,
        credential_id: UUID,
        now_ms: int,
        actor_kind: str,
        actor_id: str | None,
    ) -> None:
        async def _revoke(conn: AsyncConnection) -> None:
            row = await self._lock_credential(conn, credential_id)
            if row is None or row["user_id"] != user_id:
                raise CredentialNotFound()
            await self._set_status(conn, row, "REVOKED", now_ms, destroy=True, revoked=True)
            await conn.execute(
                """
                UPDATE exchange_accounts
                   SET status = 'DISCONNECTED', updated_ms = %s
                 WHERE account_id = %s
                """,
                (now_ms, row["account_id"]),
            )
            await self._audit(
                conn,
                now_ms,
                actor_kind,
                actor_id,
                "REVOKE",
                user_id,
                row["account_id"],
                credential_id,
                None,
            )

        await self._run(_revoke)

    async def list_metadata(self, user_id: str) -> list[CredentialMetadata]:
        async def _list(conn: AsyncConnection) -> list[CredentialMetadata]:
            result = await conn.execute(
                """
                SELECT account_id FROM exchange_accounts
                 WHERE user_id = %s
                 ORDER BY created_ms, account_id
                """,
                (user_id,),
            )
            found: list[CredentialMetadata] = []
            for row in await result.fetchall():
                found.append(await self._metadata_for(conn, row["account_id"]))
            return found

        return await self._run(_list)

    async def get_pending(self, credential_id: UUID) -> StoredCredentialForSession:
        async def _get(conn: AsyncConnection) -> StoredCredentialForSession:
            row = await self._lock_credential(conn, credential_id)
            if row is None or row["status"] != "PENDING" or row["wrapped_dek"] is None:
                raise CredentialNotFound()
            account = await self._account_for(conn, row["account_id"])
            await self._audit(
                conn,
                _now_ms(),
                "WORKER",
                None,
                "SESSION_OPEN",
                row["user_id"],
                row["account_id"],
                credential_id,
                None,
            )
            return self._session_view(row, account)

        return await self._run(_get)

    async def activate(
        self, credential_id: UUID, agent_valid_until_ms: int | None, now_ms: int
    ) -> None:
        async def _activate(conn: AsyncConnection) -> None:
            row = await self._lock_credential(conn, credential_id)
            if row is None:
                raise CredentialNotFound()
            await self._set_status(conn, row, "ACTIVE", now_ms, destroy=False, revoked=False)
            await conn.execute(
                """
                UPDATE exchange_credentials
                   SET activated_ms = %s, agent_valid_until_ms = %s
                 WHERE id = %s
                """,
                (now_ms, agent_valid_until_ms, credential_id),
            )
            await conn.execute(
                """
                UPDATE exchange_accounts
                   SET status = 'ACTIVE', updated_ms = %s
                 WHERE account_id = %s
                """,
                (now_ms, row["account_id"]),
            )
            await self._audit(
                conn,
                now_ms,
                "WORKER",
                None,
                "ACTIVATE",
                row["user_id"],
                row["account_id"],
                credential_id,
                None,
            )

        await self._run(_activate)

    async def invalidate(self, credential_id: UUID, reason_code: str, now_ms: int) -> None:
        async def _invalidate(conn: AsyncConnection) -> None:
            row = await self._lock_credential(conn, credential_id)
            if row is None:
                raise CredentialNotFound()
            was_active = row["status"] == "ACTIVE"
            await self._set_status(conn, row, "INVALID", now_ms, destroy=True, revoked=False)
            account_status = "AUTH_FAILED" if was_active else "DISCONNECTED"
            await conn.execute(
                """
                UPDATE exchange_accounts
                   SET status = %s, updated_ms = %s
                 WHERE account_id = %s
                """,
                (account_status, now_ms, row["account_id"]),
            )
            await self._audit(
                conn,
                now_ms,
                "WORKER",
                None,
                "INVALIDATE",
                row["user_id"],
                row["account_id"],
                credential_id,
                reason_code,
            )

        await self._run(_invalidate)

    async def expire_pending(self, now_ms: int, max_age_ms: int) -> int:
        async def _expire(conn: AsyncConnection) -> int:
            result = await conn.execute(
                """
                SELECT id FROM exchange_credentials
                 WHERE status = 'PENDING' AND %s - created_ms > %s
                 FOR UPDATE
                """,
                (now_ms, max_age_ms),
            )
            count = 0
            for item in await result.fetchall():
                row = await self._lock_credential(conn, item["id"])
                if row is None or row["status"] != "PENDING":
                    continue
                await self._set_status(
                    conn, row, "INVALID", now_ms, destroy=True, revoked=False
                )
                await conn.execute(
                    """
                    UPDATE exchange_accounts
                       SET status = 'DISCONNECTED', updated_ms = %s
                     WHERE account_id = %s
                    """,
                    (now_ms, row["account_id"]),
                )
                await self._audit(
                    conn,
                    now_ms,
                    "SYSTEM",
                    None,
                    "EXPIRE_PENDING",
                    row["user_id"],
                    row["account_id"],
                    row["id"],
                    "PENDING_EXPIRED",
                )
                count += 1
            return count

        return await self._run(_expire)

    async def list_pending_ids(self, limit: int) -> list[UUID]:
        check_list_limit(limit)

        async def _list(conn: AsyncConnection) -> list[UUID]:
            result = await conn.execute(
                """
                SELECT id FROM exchange_credentials
                 WHERE status = 'PENDING' AND wrapped_dek IS NOT NULL
                 ORDER BY created_ms, id
                 LIMIT %s
                """,
                (limit,),
            )
            return [row["id"] for row in await result.fetchall()]

        return await self._run(_list)

    async def list_active_expiries(self, limit: int) -> list[ActiveExpiry]:
        check_list_limit(limit)

        async def _list(conn: AsyncConnection) -> list[ActiveExpiry]:
            result = await conn.execute(
                """
                SELECT id, account_id, user_id, agent_valid_until_ms
                  FROM exchange_credentials
                 WHERE status = 'ACTIVE'
                 ORDER BY agent_valid_until_ms ASC NULLS LAST, id
                 LIMIT %s
                """,
                (limit,),
            )
            return [
                ActiveExpiry(
                    credential_id=row["id"],
                    account_id=row["account_id"],
                    user_id=row["user_id"],
                    agent_valid_until_ms=row["agent_valid_until_ms"],
                )
                for row in await result.fetchall()
            ]

        return await self._run(_list)

    async def audit_counts(self, since_ms: int) -> list[AuditCount]:
        check_since_ms(since_ms)

        async def _counts(conn: AsyncConnection) -> list[AuditCount]:
            result = await conn.execute(
                """
                SELECT actor_kind, action, account_id, user_id, COUNT(*) AS count
                  FROM credential_audit
                 WHERE occurred_ms >= %s
                 GROUP BY actor_kind, action, account_id, user_id
                 ORDER BY actor_kind, action, account_id, user_id
                 LIMIT %s
                """,
                (since_ms, AUDIT_COUNT_CAP),
            )
            return [
                AuditCount(
                    actor_kind=row["actor_kind"],
                    action=row["action"],
                    account_id=row["account_id"],
                    user_id=row["user_id"],
                    count=int(row["count"]),
                )
                for row in await result.fetchall()
            ]

        return await self._run(_counts)

    async def list_ambiguous_accounts(self, limit: int) -> list[AmbiguousAccount]:
        check_list_limit(limit)

        async def _list(conn: AsyncConnection) -> list[AmbiguousAccount]:
            result = await conn.execute(
                """
                SELECT a.account_id, a.user_id,
                       COUNT(c.id) FILTER (WHERE c.status = 'ACTIVE')
                           AS active_credential_count
                  FROM exchange_accounts AS a
                  LEFT JOIN exchange_credentials AS c
                    ON c.account_id = a.account_id
                 WHERE a.status = 'ACTIVE'
                 GROUP BY a.account_id, a.user_id
                HAVING COUNT(c.id) FILTER (WHERE c.status = 'ACTIVE') <> 1
                 ORDER BY a.account_id
                 LIMIT %s
                """,
                (limit,),
            )
            return [
                AmbiguousAccount(
                    account_id=row["account_id"],
                    user_id=row["user_id"],
                    active_credential_count=int(row["active_credential_count"]),
                )
                for row in await result.fetchall()
            ]

        return await self._run(_list)

    async def open_for_session(
        self,
        user_id: str,
        account_ref: str,
        exchange_code: str,
        now_ms: int,
        allowed_environments: frozenset[ExchangeEnvironment],
    ) -> StoredCredentialForSession:
        async def _open(conn: AsyncConnection) -> StoredCredentialForSession:
            result = await conn.execute(
                """
                SELECT * FROM exchange_accounts
                 WHERE user_id = %s AND account_ref = %s AND exchange_code = %s
                 FOR UPDATE
                """,
                (user_id, account_ref, exchange_code),
            )
            account = await result.fetchone()
            if account is None:
                raise CredentialNotFound()
            if ExchangeEnvironment(account["environment"]) not in allowed_environments:
                raise CredentialUnavailable()
            if account["status"] != "ACTIVE":
                raise CredentialUnavailable()
            creds = await conn.execute(
                """
                SELECT * FROM exchange_credentials
                 WHERE account_id = %s AND status = 'ACTIVE'
                 FOR UPDATE
                """,
                (account["account_id"],),
            )
            rows = await creds.fetchall()
            if len(rows) != 1:
                raise AmbiguousActiveCredential()
            if rows[0]["wrapped_dek"] is None:
                raise CredentialUnavailable()
            row = rows[0]
            await self._audit(
                conn,
                now_ms,
                "WORKER",
                None,
                "SESSION_OPEN",
                user_id,
                account["account_id"],
                row["id"],
                None,
            )
            await conn.execute(
                """
                UPDATE exchange_credentials
                   SET last_used_ms = %s, updated_ms = %s
                 WHERE id = %s
                """,
                (now_ms, now_ms, row["id"]),
            )
            return self._session_view(row, account)

        return await self._run(_open)

    async def export_revocations(
        self, after_audit_id: int, limit: int
    ) -> list[RevocationExport]:
        async def _export(conn: AsyncConnection) -> list[RevocationExport]:
            result = await conn.execute(
                """
                SELECT id, credential_id, action
                  FROM credential_audit
                 WHERE id > %s
                   AND action IN ('REVOKE', 'REAPPLY_REVOKE')
                   AND credential_id IS NOT NULL
                 ORDER BY id
                 LIMIT %s
                """,
                (after_audit_id, limit),
            )
            return [
                RevocationExport(
                    audit_id=row["id"],
                    credential_id=row["credential_id"],
                    action=row["action"],
                )
                for row in await result.fetchall()
            ]

        return await self._run(_export)

    async def reapply_revocations(self, credential_ids: list[UUID], now_ms: int) -> int:
        async def _reapply(conn: AsyncConnection) -> int:
            count = 0
            for credential_id in credential_ids:
                row = await self._lock_credential(conn, credential_id)
                if row is None or row["status"] == "REVOKED":
                    continue
                await self._set_status(
                    conn, row, "REVOKED", now_ms, destroy=True, revoked=True
                )
                await conn.execute(
                    """
                    UPDATE exchange_accounts
                       SET status = 'DISCONNECTED', updated_ms = %s
                     WHERE account_id = %s
                    """,
                    (now_ms, row["account_id"]),
                )
                await self._audit(
                    conn,
                    now_ms,
                    "SYSTEM",
                    None,
                    "REAPPLY_REVOKE",
                    row["user_id"],
                    row["account_id"],
                    credential_id,
                    None,
                )
                count += 1
            return count

        return await self._run(_reapply)

    async def _run(self, work: Callable[[AsyncConnection], Any]) -> Any:
        try:
            async with self._connect() as conn:
                conn.row_factory = dict_row
                conn.prepare_threshold = None
                async with conn.transaction():
                    await conn.execute(
                        "SELECT set_config('lock_timeout', %s, true)",
                        (f"{self._lock_timeout_s}s",),
                    )
                    await conn.execute(
                        "SELECT set_config('statement_timeout', %s, true)",
                        (f"{self._statement_timeout_s}s",),
                    )
                    return await work(conn)
        except CredentialStoreError:
            raise
        except _BUSY:
            raise CredentialStorageBusy() from None
        except UniqueViolation as exc:
            name = getattr(exc.diag, "constraint_name", None)
            if name == "exchange_accounts_venue_slot_uidx":
                raise AccountAlreadyConnected() from None
            if name in {
                "exchange_credentials_one_active_uidx",
                "exchange_credentials_one_pending_uidx",
            }:
                raise InvalidCredentialTransition() from None
            if name == "exchange_credentials_account_version_key":
                raise CredentialVersionMismatch() from None
            raise CredentialIntegrityError() from None
        except psycopg.Error:
            raise CredentialIntegrityError() from None
        except (ConnectionError, TimeoutError, OSError):
            raise CredentialStorageBusy() from None
        except Exception:
            raise CredentialIntegrityError() from None

    async def _audit(
        self,
        conn: AsyncConnection,
        now_ms: int,
        actor_kind: str,
        actor_id: str | None,
        action: str,
        user_id: str,
        account_id: UUID,
        credential_id: UUID | None,
        detail_code: str | None,
    ) -> None:
        await conn.execute(
            """
            INSERT INTO credential_audit (
                occurred_ms, actor_kind, actor_id, action,
                user_id, account_id, credential_id, detail_code
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                now_ms,
                actor_kind,
                actor_id,
                action,
                user_id,
                account_id,
                credential_id,
                detail_code,
            ),
        )

    async def _lock_owned_account(
        self, conn: AsyncConnection, user_id: str, account_id: UUID
    ) -> dict[str, Any]:
        result = await conn.execute(
            "SELECT * FROM exchange_accounts WHERE account_id = %s FOR UPDATE",
            (account_id,),
        )
        row = await result.fetchone()
        if row is None or row["user_id"] != user_id:
            raise CredentialNotFound()
        return row

    async def _lock_credential(
        self, conn: AsyncConnection, credential_id: UUID
    ) -> dict[str, Any] | None:
        result = await conn.execute(
            "SELECT * FROM exchange_credentials WHERE id = %s FOR UPDATE",
            (credential_id,),
        )
        return await result.fetchone()

    async def _claim_slot(self, conn: AsyncConnection, account: dict[str, Any]) -> None:
        result = await conn.execute(
            """
            SELECT 1 FROM exchange_accounts
             WHERE exchange_code = %s
               AND external_account_ref = %s
               AND status <> 'DISCONNECTED'
               AND account_id <> %s
            """,
            (
                account["exchange_code"],
                account["external_account_ref"],
                account["account_id"],
            ),
        )
        if await result.fetchone() is not None:
            raise AccountAlreadyConnected()

    async def _set_status(
        self,
        conn: AsyncConnection,
        row: dict[str, Any],
        new_status: str,
        now_ms: int,
        *,
        destroy: bool,
        revoked: bool,
    ) -> None:
        allowed = {
            ("PENDING", "ACTIVE"),
            ("PENDING", "INVALID"),
            ("PENDING", "REVOKED"),
            ("ACTIVE", "INVALID"),
            ("ACTIVE", "REVOKED"),
            # A later rotation task adds ACTIVE -> ROTATING and ROTATING -> REVOKED
            # together with their audit actions.
            ("INVALID", "REVOKED"),
        }
        if (row["status"], new_status) not in allowed:
            raise InvalidCredentialTransition()
        wrapped = None if destroy else row["wrapped_dek"]
        revoked_ms = now_ms if revoked else row["revoked_ms"]
        await conn.execute(
            """
            UPDATE exchange_credentials
               SET status = %s,
                   wrapped_dek = %s,
                   revoked_ms = %s,
                   updated_ms = %s
             WHERE id = %s
            """,
            (new_status, wrapped, revoked_ms, now_ms, row["id"]),
        )

    async def _metadata_for(
        self, conn: AsyncConnection, account_id: UUID
    ) -> CredentialMetadata:
        account_result = await conn.execute(
            "SELECT * FROM exchange_accounts WHERE account_id = %s",
            (account_id,),
        )
        account = await account_result.fetchone()
        if account is None:
            raise CredentialNotFound()
        cred_result = await conn.execute(
            """
            SELECT id, status, fingerprint, agent_valid_until_ms
              FROM exchange_credentials
             WHERE account_id = %s
             ORDER BY created_ms DESC, id DESC
             LIMIT 1
            """,
            (account_id,),
        )
        credential = await cred_result.fetchone()
        return CredentialMetadata(
            account_id=account["account_id"],
            account_ref=account["account_ref"],
            exchange_code=account["exchange_code"],
            environment=ExchangeEnvironment(account["environment"]),
            account_status=AccountStatus(account["status"]),
            label=account["label"],
            credential_id=None if credential is None else credential["id"],
            credential_status=None if credential is None else credential["status"],
            fingerprint=None if credential is None else credential["fingerprint"],
            agent_valid_until_ms=(
                None if credential is None else credential["agent_valid_until_ms"]
            ),
        )

    async def _account_for(
        self, conn: AsyncConnection, account_id: UUID
    ) -> dict[str, Any]:
        result = await conn.execute(
            "SELECT * FROM exchange_accounts WHERE account_id = %s",
            (account_id,),
        )
        account = await result.fetchone()
        if account is None:
            raise CredentialNotFound()
        return account

    def _session_view(
        self, row: dict[str, Any], account: dict[str, Any]
    ) -> StoredCredentialForSession:
        wrapped = row["wrapped_dek"]
        if wrapped is None:
            raise CredentialUnavailable()
        sealed = SealedSecret(
            ciphertext=bytes(row["ciphertext"]),
            nonce=bytes(row["nonce"]),
            wrapped_dek=bytes(wrapped),
            master_key_id=row["master_key_id"],
            master_key_version=row["master_key_version"],
            fingerprint=row["fingerprint"],
            schema_version=row["schema_version"],
            credential_version=row["credential_version"],
        )
        return StoredCredentialForSession(
            sealed=sealed,
            user_id=row["user_id"],
            account_id=row["account_id"],
            account_ref=account["account_ref"],
            external_account_ref=account["external_account_ref"],
            exchange_code=row["exchange_code"],
            environment=ExchangeEnvironment(row["environment"]),
            record_id=row["id"],
            schema_name=row["schema_name"],
            schema_version=row["schema_version"],
            credential_version=row["credential_version"],
            agent_valid_until_ms=row["agent_valid_until_ms"],
        )


def _now_ms() -> int:
    return time.time_ns() // 1_000_000
