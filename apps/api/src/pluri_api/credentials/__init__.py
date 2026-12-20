"""Credential envelope encryption. Fake key services are not exported here."""

from pluri_api.credentials.context import CredentialContext, context_for_record
from pluri_api.credentials.envelope import EnvelopeCipher, EnvelopeOpener, SealedSecret
from pluri_api.credentials.errors import (
    CredentialError,
    DecryptionFailed,
    InvalidContext,
    InvalidSecretShape,
    KeyServiceDenied,
    KeyServiceTimeout,
    KeyServiceUnavailable,
)
from pluri_api.credentials.key_service import KeyRewrapper, KeyUnwrapper, KeyWrapper

__all__ = [
    "CredentialContext",
    "context_for_record",
    "CredentialError",
    "DecryptionFailed",
    "EnvelopeCipher",
    "EnvelopeOpener",
    "InvalidContext",
    "InvalidSecretShape",
    "KeyRewrapper",
    "KeyServiceDenied",
    "KeyServiceTimeout",
    "KeyServiceUnavailable",
    "KeyUnwrapper",
    "KeyWrapper",
    "SealedSecret",
]
