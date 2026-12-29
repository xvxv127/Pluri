"""Startup checks for Supabase auth settings. Values are never echoed."""

from __future__ import annotations

_STARTUP = "Supabase issuer and JWKS URL must be set to https URLs."


class AuthSettingsError(RuntimeError):
    """The API cannot start because auth settings are missing or not https."""

    def __init__(self) -> None:
        super().__init__(_STARTUP)


def require_https_auth_settings(issuer: str, jwks_url: str) -> None:
    if not _is_https_url(issuer) or not _is_https_url(jwks_url):
        raise AuthSettingsError()


def _is_https_url(value: object) -> bool:
    return isinstance(value, str) and value.startswith("https://") and len(value) > 8
