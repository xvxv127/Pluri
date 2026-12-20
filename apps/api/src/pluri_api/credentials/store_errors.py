"""Credential store errors. Messages never carry ids, addresses, or secrets."""

from pluri_api.credentials.errors import CredentialError


class CredentialStoreError(Exception):
    """Base store error. The message never contains a value."""

    _message = "credential store error"

    def __init__(self) -> None:
        super().__init__(self._message)

    def __str__(self) -> str:
        return self._message

    def __repr__(self) -> str:
        return f"{type(self).__name__}()"


class CredentialNotFound(CredentialStoreError):
    """Missing record, or a record that belongs to someone else."""

    _message = "credential not found"


class AccountAlreadyConnected(CredentialStoreError):
    """The venue account slot is held. The message does not name the holder."""

    _message = "account already connected"


class CredentialUnavailable(CredentialStoreError, CredentialError):
    _message = "credential unavailable"

    def __init__(self) -> None:
        CredentialError.__init__(self)


class AmbiguousActiveCredential(CredentialUnavailable):
    """Zero or more than one ACTIVE row while the account itself is ACTIVE."""

    _message = "ambiguous active credential"


class InvalidCredentialTransition(CredentialStoreError):
    _message = "invalid credential transition"


class CredentialStorageBusy(CredentialStoreError):
    _message = "credential storage busy"


class CredentialIntegrityError(CredentialStoreError):
    _message = "credential integrity check failed"


class CredentialVersionMismatch(CredentialStoreError):
    _message = "credential version mismatch"


class InjectedAuditFailure(Exception):
    """TEST ONLY. Raised by the in-memory store when audit writes are armed to fail."""
