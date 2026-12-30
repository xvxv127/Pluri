"""Activate one PENDING credential. No scheduling, no logging of values."""

from __future__ import annotations

from collections.abc import Callable
from enum import StrEnum
from uuid import UUID

from eth_account import Account
from pydantic import SecretStr

from pluri_api.credentials.context import context_for_record
from pluri_api.credentials.envelope import EnvelopeOpener
from pluri_api.credentials.errors import (
    DecryptionFailed,
    InvalidContext,
    InvalidSecretShape,
    KeyServiceDenied,
    KeyServiceTimeout,
    KeyServiceUnavailable,
)
from pluri_api.credentials.session_provider import (
    HYPERLIQUID_AGENT_SCHEMA,
    RuntimeFactory,
    map_hyperliquid_agent_v1,
)
from pluri_api.credentials.store import CredentialWorkerStore
from pluri_api.credentials.store_errors import (
    CredentialNotFound,
    CredentialStorageBusy,
    InvalidCredentialTransition,
)
from pluri_api.domain.enums import ExchangeEnvironment
from pluri_api.domain.errors import TradingError
from pluri_api.exchanges.hyperliquid.adapter import AGENT_SECRET_NAME, AgentApprovalOutcome
from pluri_api.exchanges.session import AdapterSession

ClockMs = Callable[[], int]

_INVALID_REASONS = {
    AgentApprovalOutcome.NOT_LISTED: "AGENT_NOT_APPROVED",
    AgentApprovalOutcome.EXPIRED: "AGENT_EXPIRED",
    AgentApprovalOutcome.NO_EXPIRY_INFO: "AGENT_NO_EXPIRY",
    AgentApprovalOutcome.ACCOUNT_MODE_UNSUPPORTED: "ACCOUNT_MODE",
    AgentApprovalOutcome.KEY_UNUSABLE: "UNREADABLE",
}


class ActivationOutcome(StrEnum):
    ACTIVATED = "ACTIVATED"
    INVALIDATED = "INVALIDATED"
    RETRY_LATER = "RETRY_LATER"
    NOTHING_TO_DO = "NOTHING_TO_DO"


class PendingCredentialActivator:
    """Phase-2 worker check. A temporary failure never invalidates a key."""

    def __init__(
        self,
        store: CredentialWorkerStore,
        opener: EnvelopeOpener,
        runtime_factory: RuntimeFactory,
        clock_ms: ClockMs,
    ) -> None:
        self._store = store
        self._opener = opener
        self._runtime_factory = runtime_factory
        self._clock_ms = clock_ms

    async def activate_pending(self, credential_id: UUID) -> ActivationOutcome:
        runtime = None
        opened: dict[str, SecretStr] | None = None
        mapped: dict[str, SecretStr] | None = None
        session: AdapterSession | None = None
        secret: SecretStr | None = None
        try:
            try:
                stored = await self._store.get_pending(credential_id)
            except (CredentialNotFound, InvalidCredentialTransition):
                return ActivationOutcome.NOTHING_TO_DO

            if stored.environment is not ExchangeEnvironment.TESTNET:
                await self._invalidate(credential_id, "ENVIRONMENT_NOT_ALLOWED")
                return ActivationOutcome.INVALIDATED
            if stored.schema_name != HYPERLIQUID_AGENT_SCHEMA:
                await self._invalidate(credential_id, "SCHEMA_NOT_SUPPORTED")
                return ActivationOutcome.INVALIDATED

            context = context_for_record(
                stored.user_id,
                stored.account_id,
                stored.exchange_code,
                stored.environment,
                stored.record_id,
                stored.schema_version,
                stored.credential_version,
            )
            opened = self._opener.open_secret(stored.sealed, context)
            mapped = map_hyperliquid_agent_v1(opened)
            found = mapped.get(AGENT_SECRET_NAME)
            if not isinstance(found, SecretStr):
                await self._invalidate(credential_id, "UNREADABLE")
                return ActivationOutcome.INVALIDATED
            secret = found
            derived = _derived_address(secret)
            if derived is None:
                await self._invalidate(credential_id, "UNREADABLE")
                return ActivationOutcome.INVALIDATED
            if derived.lower() == stored.external_account_ref.lower():
                await self._invalidate(credential_id, "MAIN_WALLET_KEY")
                return ActivationOutcome.INVALIDATED

            runtime = await self._runtime_factory.build(
                stored.exchange_code,
                stored.environment,
                stored.external_account_ref,
            )
            session = AdapterSession(
                account_ref=stored.account_ref,
                exchange_code=stored.exchange_code,
                environment=stored.environment,
                secrets=mapped,
            )
            approval = await runtime.adapter.check_agent_approval(session)
            if approval.outcome is AgentApprovalOutcome.APPROVED:
                if approval.valid_until_ms is None:
                    await self._invalidate(credential_id, "AGENT_NO_EXPIRY")
                    return ActivationOutcome.INVALIDATED
                await self._store.activate(
                    credential_id, approval.valid_until_ms, self._clock_ms()
                )
                return ActivationOutcome.ACTIVATED
            reason = _INVALID_REASONS.get(approval.outcome)
            if reason is None:
                return ActivationOutcome.RETRY_LATER
            await self._invalidate(credential_id, reason)
            return ActivationOutcome.INVALIDATED
        except (
            KeyServiceUnavailable,
            KeyServiceTimeout,
            KeyServiceDenied,
            CredentialStorageBusy,
        ):
            return ActivationOutcome.RETRY_LATER
        except (DecryptionFailed, InvalidSecretShape, InvalidContext):
            try:
                await self._invalidate(credential_id, "UNREADABLE")
            except CredentialStorageBusy:
                return ActivationOutcome.RETRY_LATER
            except (CredentialNotFound, InvalidCredentialTransition):
                return ActivationOutcome.NOTHING_TO_DO
            return ActivationOutcome.INVALIDATED
        except (TradingError, OSError, TimeoutError, ConnectionError):
            return ActivationOutcome.RETRY_LATER
        except Exception:
            return ActivationOutcome.RETRY_LATER
        finally:
            session = None
            opened = None
            mapped = None
            secret = None
            del session
            del opened
            del mapped
            del secret
            if runtime is not None:
                await runtime.aclose()

    async def _invalidate(self, credential_id: UUID, reason: str) -> None:
        await self._store.invalidate(credential_id, reason, self._clock_ms())

    def __repr__(self) -> str:
        return "PendingCredentialActivator()"

    def __str__(self) -> str:
        return "PendingCredentialActivator()"


def _derived_address(secret: SecretStr) -> str | None:
    try:
        return Account.from_key(secret.get_secret_value()).address
    except Exception:
        return None
