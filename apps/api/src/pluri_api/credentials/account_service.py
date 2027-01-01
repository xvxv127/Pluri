"""Disconnect one owned account. No HTTP, no logging."""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol
from uuid import UUID

from pluri_api.credentials.store import CredentialMetadata
from pluri_api.credentials.store_errors import CredentialStorageBusy
from pluri_api.domain.enums import AccountStatus

ClockMs = Callable[[], int]


class DisconnectTemporary(Exception):
    """Expected temporary store failure. The message carries no values."""

    def __init__(self) -> None:
        super().__init__("temporarily unavailable")

    def __repr__(self) -> str:
        return "DisconnectTemporary()"

    def __str__(self) -> str:
        return "temporarily unavailable"


class DisconnectStoreLike(Protocol):
    async def list_metadata(self, user_id: str) -> list[CredentialMetadata]: ...

    async def revoke(
        self,
        user_id: str,
        credential_id: UUID,
        now_ms: int,
        actor_kind: str,
        actor_id: str | None,
    ) -> None: ...


class AccountDisconnector:
    """Revoke the live credential for one account owned by the user."""

    def __init__(self, store: DisconnectStoreLike, clock_ms: ClockMs) -> None:
        self._store = store
        self._clock_ms = clock_ms

    async def disconnect(self, user_id: str, account_id: UUID) -> bool:
        try:
            rows = await self._store.list_metadata(user_id)
            found = next((row for row in rows if row.account_id == account_id), None)
            if found is None:
                return False
            if found.account_status is AccountStatus.DISCONNECTED:
                return True
            credential_id = found.credential_id
            status = found.credential_status
            if credential_id is None or status == "REVOKED":
                raise RuntimeError("account has no credential to revoke")
            await self._store.revoke(
                user_id,
                credential_id,
                self._clock_ms(),
                "USER",
                user_id,
            )
            return True
        except CredentialStorageBusy:
            raise DisconnectTemporary() from None

    def __repr__(self) -> str:
        return "AccountDisconnector()"

    def __str__(self) -> str:
        return "AccountDisconnector()"
