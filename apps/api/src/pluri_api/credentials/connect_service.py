"""Phase-1 connect for an exchange agent key. No HTTP, no exchange call, no logging."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from eth_account import Account
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from pluri_api.credentials.context import context_for_record
from pluri_api.credentials.envelope import EnvelopeCipher
from pluri_api.credentials.errors import (
    CredentialError,
    KeyServiceDenied,
    KeyServiceTimeout,
    KeyServiceUnavailable,
)
from pluri_api.credentials.store import CredentialWriterStore
from pluri_api.credentials.store_errors import (
    AccountAlreadyConnected,
    CredentialStorageBusy,
    CredentialStoreError,
)
from pluri_api.domain.enums import ExchangeEnvironment

Clock = Callable[[], int]
IdSource = Callable[[], UUID]

_EXCHANGE = "hyperliquid"
_SCHEMA_NAME = "hyperliquid.agent.v1"
_SCHEMA_VERSION = 1
_MASTER_ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")
_AGENT_KEY = re.compile(r"(?:0x)?[0-9a-fA-F]{64}")
_ACCEPTED = "This key could not be accepted."
_TEMPORARY = "The connection could not be completed. Please try again."
_REASONS = frozenset(
    {"invalid_request", "account_unavailable", "temporarily_unavailable"}
)
_MESSAGES = {
    "invalid_request": _ACCEPTED,
    "account_unavailable": _ACCEPTED,
    "temporarily_unavailable": _TEMPORARY,
}


class ConnectRejected(Exception):
    """Fixed refusal. The message never carries a key, address, or id."""

    def __init__(self, reason: str) -> None:
        if reason not in _REASONS:
            reason = "temporarily_unavailable"
        self.reason = reason
        super().__init__(_MESSAGES[reason])

    def __str__(self) -> str:
        return _MESSAGES[self.reason]

    def __repr__(self) -> str:
        return "ConnectRejected()"


class ConnectRequest(BaseModel):
    """Inbound connect fields. Repr and str never show the agent key."""

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        hide_input_in_errors=True,
    )

    exchange_code: Literal["hyperliquid"]
    environment: Literal["testnet"]
    master_address: str
    agent_private_key: SecretStr
    label: str | None = Field(default=None, max_length=40)

    @field_validator("master_address")
    @classmethod
    def _check_master_address(cls, value: str) -> str:
        if not isinstance(value, str) or _MASTER_ADDRESS.fullmatch(value) is None:
            raise ValueError("master address is invalid")
        return value

    @field_validator("agent_private_key")
    @classmethod
    def _check_agent_key(cls, value: SecretStr) -> SecretStr:
        text = value.get_secret_value()
        if not isinstance(text, str) or text == "":
            raise ValueError("agent key is invalid")
        if any(ch.isspace() for ch in text):
            raise ValueError("agent key is invalid")
        if _AGENT_KEY.fullmatch(text) is None:
            raise ValueError("agent key is invalid")
        return value

    @field_validator("label")
    @classmethod
    def _check_label(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str) or len(value) > 40:
            raise ValueError("label is invalid")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
            raise ValueError("label is invalid")
        return value

    def __repr__(self) -> str:
        return "ConnectRequest()"

    def __str__(self) -> str:
        return "ConnectRequest()"


@dataclass(frozen=True)
class ConnectResult:
    """Public connect metadata. No address and no ciphertext."""

    account_id: UUID
    credential_id: UUID
    fingerprint: str
    status: Literal["PENDING"]

    def __repr__(self) -> str:
        return "ConnectResult()"

    def __str__(self) -> str:
        return "ConnectResult()"


class ConnectService:
    """Stores a PENDING agent key. The API never calls the exchange."""

    def __init__(
        self,
        store: CredentialWriterStore,
        cipher: EnvelopeCipher,
        clock: Clock,
        id_source: IdSource,
    ) -> None:
        self._store = store
        self._cipher = cipher
        self._clock = clock
        self._id_source = id_source

    async def connect(self, user_id: str, request: ConnectRequest) -> ConnectResult:
        try:
            return await self._connect(user_id, request)
        except ConnectRejected:
            raise
        except AccountAlreadyConnected:
            raise ConnectRejected("account_unavailable") from None
        except (
            KeyServiceUnavailable,
            KeyServiceDenied,
            KeyServiceTimeout,
            CredentialStorageBusy,
        ):
            raise ConnectRejected("temporarily_unavailable") from None
        except (CredentialError, CredentialStoreError):
            raise ConnectRejected("temporarily_unavailable") from None
        except Exception:
            raise ConnectRejected("temporarily_unavailable") from None

    async def _connect(self, user_id: str, request: ConnectRequest) -> ConnectResult:
        if not isinstance(request, ConnectRequest):
            raise ConnectRejected("invalid_request")
        pasted = request.agent_private_key.get_secret_value()
        derived = _derived_address(pasted)
        if derived is None:
            raise ConnectRejected("invalid_request")
        if derived.lower() == request.master_address.lower():
            raise ConnectRejected("invalid_request")

        master = request.master_address.lower()
        now_ms = self._clock()
        account_ref = "acct_" + self._id_source().hex
        account_id = await self._store.create_account(
            user_id,
            account_ref,
            _EXCHANGE,
            master,
            ExchangeEnvironment.TESTNET,
            request.label,
            now_ms,
        )
        credential_version = await self._store.next_credential_version(user_id, account_id)
        record_id = self._id_source()
        context = context_for_record(
            user_id,
            account_id,
            _EXCHANGE,
            ExchangeEnvironment.TESTNET,
            record_id,
            _SCHEMA_VERSION,
            credential_version,
        )
        sealed = self._cipher.seal_secret(
            {"agent_private_key": SecretStr(pasted)},
            context,
        )
        metadata = await self._store.put(
            user_id,
            account_id,
            record_id,
            sealed,
            _SCHEMA_NAME,
            now_ms,
        )
        if (
            metadata.credential_id is None
            or metadata.fingerprint is None
            or metadata.credential_status != "PENDING"
        ):
            raise ConnectRejected("temporarily_unavailable")
        return ConnectResult(
            account_id=metadata.account_id,
            credential_id=metadata.credential_id,
            fingerprint=metadata.fingerprint,
            status="PENDING",
        )

    def __repr__(self) -> str:
        return "ConnectService()"

    def __str__(self) -> str:
        return "ConnectService()"


def _derived_address(pasted: str) -> str | None:
    try:
        return Account.from_key(pasted).address
    except Exception:
        return None
