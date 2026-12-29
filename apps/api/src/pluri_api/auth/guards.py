"""Assurance guards and FastAPI dependencies for verified access tokens."""

from __future__ import annotations

import base64
import json
from collections.abc import Callable
from dataclasses import dataclass

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from pluri_api.auth.keys import JwkSet
from pluri_api.auth.models import (
    AuthenticatedUser,
    AuthFailed,
    InsufficientAssurance,
    RecentLoginRequired,
)
from pluri_api.auth.verify import verify_access_token

KeysProvider = Callable[[str | None], JwkSet]
Clock = Callable[[], int]


def require_aal2(user: AuthenticatedUser) -> None:
    if user.aal != "aal2":
        raise InsufficientAssurance()


def require_recent_login(
    user: AuthenticatedUser,
    now_s: int,
    max_age_s: int = 300,
) -> None:
    last = user.last_auth_s
    if last is None:
        raise RecentLoginRequired()
    if last > now_s + 30:
        raise RecentLoginRequired()
    if now_s - last > max_age_s:
        raise RecentLoginRequired()


def require_sensitive(
    user: AuthenticatedUser,
    now_s: int,
    max_age_s: int = 300,
) -> None:
    require_aal2(user)
    require_recent_login(user, now_s, max_age_s)


@dataclass(frozen=True)
class AuthDependencies:
    current_user: Callable[..., AuthenticatedUser]
    aal2_user: Callable[..., AuthenticatedUser]
    sensitive_user: Callable[..., AuthenticatedUser]


def build_auth_dependencies(
    keys_provider: KeysProvider,
    issuer: str,
    audience: str,
    clock: Clock,
) -> AuthDependencies:
    def current_user(request: Request) -> AuthenticatedUser:
        token = _bearer_token(request)
        try:
            keys = keys_provider(_unverified_kid(token))
        except Exception:
            raise AuthFailed() from None
        return verify_access_token(
            token,
            keys,
            issuer=issuer,
            audience=audience,
            now_s=clock(),
        )

    def aal2_user(request: Request) -> AuthenticatedUser:
        user = current_user(request)
        require_aal2(user)
        return user

    def sensitive_user(request: Request) -> AuthenticatedUser:
        user = current_user(request)
        require_sensitive(user, clock())
        return user

    return AuthDependencies(
        current_user=current_user,
        aal2_user=aal2_user,
        sensitive_user=sensitive_user,
    )


def install_auth_handlers(app: FastAPI) -> None:
    """Map auth errors to fixed HTTP bodies."""

    @app.exception_handler(AuthFailed)
    async def _unauthorized(_request: Request, _exc: AuthFailed) -> JSONResponse:
        return JSONResponse(
            status_code=401,
            content={"error": "unauthorized"},
            headers={"WWW-Authenticate": "Bearer"},
        )

    @app.exception_handler(InsufficientAssurance)
    async def _mfa(_request: Request, _exc: InsufficientAssurance) -> JSONResponse:
        return JSONResponse(status_code=403, content={"error": "mfa_required"})

    @app.exception_handler(RecentLoginRequired)
    async def _recent(_request: Request, _exc: RecentLoginRequired) -> JSONResponse:
        return JSONResponse(status_code=403, content={"error": "recent_login_required"})


def _unverified_kid(token: str) -> str | None:
    """Read kid from the token header for cache lookup only. Never trusted."""
    parts = token.split(".")
    if len(parts) != 3 or parts[0] == "":
        return None
    pad = (-len(parts[0])) % 4
    try:
        raw = base64.urlsafe_b64decode(parts[0] + ("=" * pad))
        header = json.loads(raw.decode("utf-8"))
    except (ValueError, TypeError, UnicodeDecodeError):
        return None
    if not isinstance(header, dict):
        return None
    kid = header.get("kid")
    if isinstance(kid, str) and kid != "":
        return kid
    return None


def _bearer_token(request: Request) -> str:
    values = request.headers.getlist("authorization")
    if len(values) != 1:
        raise AuthFailed()
    header = values[0]
    if " " not in header:
        raise AuthFailed()
    scheme, token = header.split(" ", 1)
    if scheme.lower() != "bearer" or token == "" or token[:1] == " " or " " in token:
        raise AuthFailed()
    return token
