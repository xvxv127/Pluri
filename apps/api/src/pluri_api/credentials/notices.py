"""Credential notices. Nothing here sends mail or opens a secret."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol
from uuid import UUID


class NoticeKind(StrEnum):
    AGENT_EXPIRING_SOON = "AGENT_EXPIRING_SOON"
    AGENT_EXPIRED = "AGENT_EXPIRED"


@dataclass(frozen=True)
class CredentialNotice:
    """One notice. Repr and str never show ids, keys, or addresses."""

    kind: NoticeKind
    user_id: str
    account_id: UUID
    credential_id: UUID
    days_left: int | None
    dedupe_key: str

    def __repr__(self) -> str:
        return "CredentialNotice()"

    def __str__(self) -> str:
        return "CredentialNotice()"


class NoticeSink(Protocol):
    """Receives one notice. May raise. A future persistent sink must dedupe on dedupe_key."""

    async def send(self, notice: CredentialNotice) -> None: ...


class InMemoryNoticeSink:
    """TEST DOUBLE. Keeps notices in a list and can be told to fail."""

    def __init__(self) -> None:
        self.notices: list[CredentialNotice] = []
        self._fail = False

    def arm_failure(self) -> None:
        """TEST ONLY. The next send fails until failure is cleared."""
        self._fail = True

    def clear_failure(self) -> None:
        """TEST ONLY."""
        self._fail = False

    async def send(self, notice: CredentialNotice) -> None:
        if self._fail:
            raise RuntimeError("notice sink failed")
        self.notices.append(notice)

    def __repr__(self) -> str:
        return "InMemoryNoticeSink()"

    def __str__(self) -> str:
        return "InMemoryNoticeSink()"
