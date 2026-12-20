"""Key-service protocols. The type split matches the three roles."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from pluri_api.credentials.context import CredentialContext


@dataclass(frozen=True)
class GeneratedDataKey:
    """A fresh data key. Repr never shows key bytes."""

    plaintext_dek: bytes
    wrapped_dek: bytes
    master_key_id: str
    master_key_version: int

    def __repr__(self) -> str:
        return (
            "GeneratedDataKey("
            f"plaintext_dek_len={len(self.plaintext_dek)}, "
            f"wrapped_dek_len={len(self.wrapped_dek)}, "
            f"master_key_id_len={len(self.master_key_id)}, "
            f"master_key_version_len={len(str(self.master_key_version))})"
        )

    def __str__(self) -> str:
        return repr(self)


class KeyWrapper(Protocol):
    """API and rotation roles: generate and wrap only."""

    def generate_data_key(self, context: CredentialContext) -> GeneratedDataKey: ...


class KeyUnwrapper(Protocol):
    """Worker and rotation roles: unwrap only."""

    def unwrap_data_key(
        self,
        wrapped_dek: bytes,
        master_key_id: str,
        master_key_version: int,
        context: CredentialContext,
    ) -> bytes: ...


class KeyRewrapper(Protocol):
    """Rotation helper: re-wrap a data key under a new master key version."""

    def rewrap_data_key(
        self,
        wrapped_dek: bytes,
        master_key_id: str,
        master_key_version: int,
        new_master_key_version: int,
        context: CredentialContext,
    ) -> tuple[bytes, int]: ...
