"""Pause store errors. Messages never carry ids, addresses, or secrets."""


class PauseStoreError(Exception):
    """Base store error. The message never contains a value."""

    _message = "pause store error"

    def __init__(self) -> None:
        super().__init__(self._message)

    def __str__(self) -> str:
        return self._message

    def __repr__(self) -> str:
        return f"{type(self).__name__}()"


class PauseStateUnknown(PauseStoreError):
    """The global pause row is missing. Callers must fail closed."""

    _message = "pause state unknown"


class PauseInvalidInput(PauseStoreError):
    """A pause write was refused. The message does not name the field value."""

    _message = "pause input refused"


class PauseStorageBusy(PauseStoreError):
    _message = "pause storage busy"


class PauseIntegrityError(PauseStoreError):
    _message = "pause integrity check failed"
