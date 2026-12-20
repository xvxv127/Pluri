"""TEST DOUBLE. In-memory fake key service for tests and later fakes only.

This module is not a production key service. It must not be imported from
app wiring, routes, settings, or schedulers. It is not exported from
``pluri_api.credentials``.
"""

from __future__ import annotations

import os
from enum import StrEnum

from pluri_api.credentials.context import CredentialContext
from pluri_api.credentials.crypto import KEY_LENGTH, DataKey, seal
from pluri_api.credentials.crypto import open as open_aead
from pluri_api.credentials.errors import (
    DecryptionFailed,
    InvalidContext,
    KeyServiceDenied,
    KeyServiceTimeout,
    KeyServiceUnavailable,
)
from pluri_api.credentials.key_service import GeneratedDataKey


class KeyServiceRole(StrEnum):
    API = "API"
    WORKER = "WORKER"
    ROTATION = "ROTATION"


class FakeFault(StrEnum):
    UNAVAILABLE = "unavailable"
    DENIED = "denied"
    TIMEOUT = "timeout"


class FakeKeyService:
    """TEST DOUBLE. Holds random master keys in memory. Not for production."""

    def __init__(self, master_key_id: str = "fake-master") -> None:
        if not isinstance(master_key_id, str) or master_key_id == "":
            raise InvalidContext()
        self._master_key_id = master_key_id
        self._keys: dict[tuple[str, int], bytes] = {}
        self._enabled: dict[tuple[str, int], bool] = {}
        self._current_version = 1
        self._fault: FakeFault | None = None
        self.add_master_key_version()

    def add_master_key_version(self) -> int:
        version = self._current_version
        slot = (self._master_key_id, version)
        if slot not in self._keys:
            self._keys[slot] = os.urandom(KEY_LENGTH)
            self._enabled[slot] = True
        self._current_version = version + 1
        return version

    def disable_master_key_version(self, version: int) -> None:
        slot = (self._master_key_id, version)
        if slot in self._enabled:
            self._enabled[slot] = False

    def inject_fault(self, fault: FakeFault | None) -> None:
        self._fault = fault

    def handle(self, role: KeyServiceRole) -> FakeKeyServiceHandle:
        return FakeKeyServiceHandle(self, role)

    def _raise_if_fault(self) -> None:
        if self._fault is FakeFault.UNAVAILABLE:
            raise KeyServiceUnavailable()
        if self._fault is FakeFault.DENIED:
            raise KeyServiceDenied()
        if self._fault is FakeFault.TIMEOUT:
            raise KeyServiceTimeout()

    def _master_key(self, master_key_id: str, version: int) -> bytes:
        slot = (master_key_id, version)
        material = self._keys.get(slot)
        if material is None:
            raise DecryptionFailed()
        if not self._enabled.get(slot, False):
            raise KeyServiceUnavailable()
        return material

    def generate_data_key(
        self, context: CredentialContext, role: KeyServiceRole
    ) -> GeneratedDataKey:
        self._raise_if_fault()
        if role is KeyServiceRole.WORKER:
            raise KeyServiceDenied()
        if not isinstance(context, CredentialContext):
            raise InvalidContext()
        plaintext = os.urandom(KEY_LENGTH)
        version = self._current_version - 1
        wrapped = self._wrap(plaintext, context, self._master_key_id, version)
        return GeneratedDataKey(
            plaintext_dek=plaintext,
            wrapped_dek=wrapped,
            master_key_id=self._master_key_id,
            master_key_version=version,
        )

    def wrap_data_key(
        self,
        plaintext_dek: bytes,
        context: CredentialContext,
        role: KeyServiceRole,
    ) -> tuple[bytes, str, int]:
        self._raise_if_fault()
        if role is KeyServiceRole.WORKER:
            raise KeyServiceDenied()
        version = self._current_version - 1
        wrapped = self._wrap(plaintext_dek, context, self._master_key_id, version)
        return wrapped, self._master_key_id, version

    def unwrap_data_key(
        self,
        wrapped_dek: bytes,
        master_key_id: str,
        master_key_version: int,
        context: CredentialContext,
        role: KeyServiceRole,
    ) -> bytes:
        self._raise_if_fault()
        if role is KeyServiceRole.API:
            raise KeyServiceDenied()
        if not isinstance(context, CredentialContext):
            raise InvalidContext()
        master = self._master_key(master_key_id, master_key_version)
        return self._unwrap(wrapped_dek, master, context)

    def rewrap_data_key(
        self,
        wrapped_dek: bytes,
        master_key_id: str,
        master_key_version: int,
        new_master_key_version: int,
        context: CredentialContext,
        role: KeyServiceRole,
    ) -> tuple[bytes, int]:
        self._raise_if_fault()
        if role is not KeyServiceRole.ROTATION:
            raise KeyServiceDenied()
        new_slot = (master_key_id, new_master_key_version)
        if new_slot not in self._keys or not self._enabled.get(new_slot, False):
            raise KeyServiceUnavailable()
        plaintext = self.unwrap_data_key(
            wrapped_dek,
            master_key_id,
            master_key_version,
            context,
            role,
        )
        try:
            wrapped = self._wrap(
                plaintext, context, master_key_id, new_master_key_version
            )
        finally:
            wiped = bytearray(plaintext)
            for index in range(len(wiped)):
                wiped[index] = 0
        return wrapped, new_master_key_version

    def _wrap(
        self,
        plaintext_dek: bytes,
        context: CredentialContext,
        master_key_id: str,
        version: int,
    ) -> bytes:
        master = self._master_key(master_key_id, version)
        nonce, ciphertext = seal(plaintext_dek, DataKey(master), context.to_aad())
        return nonce + ciphertext

    def _unwrap(self, wrapped_dek: bytes, master: bytes, context: CredentialContext) -> bytes:
        if not isinstance(wrapped_dek, (bytes, bytearray)) or len(wrapped_dek) < 12 + 16:
            raise DecryptionFailed()
        nonce = bytes(wrapped_dek[:12])
        ciphertext = bytes(wrapped_dek[12:])
        opened = open_aead(ciphertext, nonce, master, context.to_aad())
        if len(opened) != KEY_LENGTH:
            raise DecryptionFailed()
        return opened


class FakeKeyServiceHandle:
    """TEST DOUBLE role handle. Permissions follow API, WORKER, or ROTATION."""

    def __init__(self, service: FakeKeyService, role: KeyServiceRole) -> None:
        self._service = service
        self._role = role

    def generate_data_key(self, context: CredentialContext) -> GeneratedDataKey:
        return self._service.generate_data_key(context, self._role)

    def wrap_data_key(
        self, plaintext_dek: bytes, context: CredentialContext
    ) -> tuple[bytes, str, int]:
        return self._service.wrap_data_key(plaintext_dek, context, self._role)

    def unwrap_data_key(
        self,
        wrapped_dek: bytes,
        master_key_id: str,
        master_key_version: int,
        context: CredentialContext,
    ) -> bytes:
        return self._service.unwrap_data_key(
            wrapped_dek,
            master_key_id,
            master_key_version,
            context,
            self._role,
        )

    def rewrap_data_key(
        self,
        wrapped_dek: bytes,
        master_key_id: str,
        master_key_version: int,
        new_master_key_version: int,
        context: CredentialContext,
    ) -> tuple[bytes, int]:
        return self._service.rewrap_data_key(
            wrapped_dek,
            master_key_id,
            master_key_version,
            new_master_key_version,
            context,
            self._role,
        )

    def __repr__(self) -> str:
        return "FakeKeyServiceHandle()"

    def __str__(self) -> str:
        return "FakeKeyServiceHandle()"
