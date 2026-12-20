"""Credential errors. Messages and repr never carry values."""


class CredentialError(Exception):
    """Base error for credential handling. The message never contains a secret or id."""

    _message = "credential error"

    def __init__(self) -> None:
        super().__init__(self._message)

    def __str__(self) -> str:
        return self._message

    def __repr__(self) -> str:
        return f"{type(self).__name__}()"


class DecryptionFailed(CredentialError):
    """Every open failure uses this one message, including tag and context mismatch."""

    _message = "decryption failed"


class KeyServiceUnavailable(CredentialError):
    _message = "key service unavailable"


class KeyServiceDenied(CredentialError):
    _message = "key service denied"


class KeyServiceTimeout(CredentialError):
    _message = "key service timeout"


class InvalidSecretShape(CredentialError):
    _message = "invalid secret shape"


class InvalidContext(CredentialError):
    _message = "invalid credential context"


class InvalidKeyMaterial(CredentialError):
    _message = "invalid key material"


class SessionUnavailable(CredentialError):
    """Session open failed for a reason that is not already a credential error."""

    _message = "session unavailable"
