"""Authenticated user and auth errors. Errors carry a fixed code only."""

from __future__ import annotations

from typing import Literal

from pydantic import field_validator

from pluri_api.domain.models import DomainModel, Text

Aal = Literal["aal1", "aal2"]


class AuthFailed(Exception):
    """Token verification failed. The message is a fixed code only."""

    def __init__(self) -> None:
        super().__init__("unauthorized")


class InsufficientAssurance(Exception):
    """The session is not aal2."""

    def __init__(self) -> None:
        super().__init__("mfa_required")


class RecentLoginRequired(Exception):
    """The last authentication is missing or too old."""

    def __init__(self) -> None:
        super().__init__("recent_login_required")


class AuthenticatedUser(DomainModel):
    """Verified access-token identity. No email, phone, or raw claims."""

    user_id: Text
    aal: Aal
    session_id: str | None = None
    issued_at_s: int
    expires_at_s: int
    last_auth_s: int | None = None

    @field_validator("issued_at_s", "expires_at_s", "last_auth_s", mode="before")
    @classmethod
    def times_are_plain_int(cls, value: object) -> object:
        if value is None:
            return value
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("a whole number is required")
        return value

    def __repr__(self) -> str:
        return "AuthenticatedUser()"

    def __str__(self) -> str:
        return "AuthenticatedUser()"
