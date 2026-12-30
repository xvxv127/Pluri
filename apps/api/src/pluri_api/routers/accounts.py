"""Connect an exchange key. Auth runs before the body is read."""

from __future__ import annotations

import json
from typing import Protocol

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from pluri_api.auth.guards import AuthDependencies
from pluri_api.auth.models import AuthenticatedUser
from pluri_api.credentials.connect_service import (
    ConnectRejected,
    ConnectRequest,
    ConnectResult,
)
from pluri_api.rate_limit import SlidingWindowLimiter

_BODY_CAP = 4096
_USER_LIMIT = 5
_ADDRESS_LIMIT = 20
_WINDOW_S = 600
_NO_STORE = {"Cache-Control": "no-store"}


class ConnectServiceLike(Protocol):
    async def connect(self, user_id: str, request: ConnectRequest) -> ConnectResult: ...


def connect_router(
    deps: AuthDependencies,
    service: ConnectServiceLike,
    limiter: SlidingWindowLimiter,
) -> APIRouter:
    router = APIRouter()

    @router.post("/v1/accounts/connect")
    async def connect(
        request: Request,
        user: AuthenticatedUser = Depends(deps.sensitive_user),
    ) -> JSONResponse:
        limited = _rate_limited(request, user.user_id, limiter)
        if limited is not None:
            return limited

        if not _is_json_content_type(request.headers.get("content-type")):
            return _answer(415, {"error": "unsupported_media_type"})

        body = await _read_capped_body(request)
        if body is None:
            return _answer(413, {"error": "too_large"})

        try:
            payload = json.loads(body.decode("utf-8"))
            connect_request = ConnectRequest.model_validate(payload)
        except (
            UnicodeDecodeError,
            json.JSONDecodeError,
            ValidationError,
            ValueError,
            RecursionError,
        ):
            return _answer(400, {"error": "key_not_accepted"})

        try:
            result = await service.connect(user.user_id, connect_request)
        except ConnectRejected as rejected:
            if rejected.reason == "temporarily_unavailable":
                return _answer(503, {"error": "temporarily_unavailable"})
            return _answer(400, {"error": "key_not_accepted"})
        except Exception:
            return _answer(500, {"error": "internal_error"})

        return _answer(
            201,
            {
                "account_id": str(result.account_id),
                "credential_id": str(result.credential_id),
                "fingerprint": result.fingerprint,
                "status": result.status,
            },
        )

    return router


def _rate_limited(
    request: Request,
    user_id: str,
    limiter: SlidingWindowLimiter,
) -> JSONResponse | None:
    user_retry = limiter.hit(f"user:{user_id}", _USER_LIMIT, _WINDOW_S)
    # Use only the direct connection address. Do not trust forwarded headers.
    # VERIFY: behind Fly the proxy address must be handled at deploy.
    address = request.client.host if request.client is not None else "unknown"
    address_retry = limiter.hit(f"addr:{address}", _ADDRESS_LIMIT, _WINDOW_S)
    retry_after = _max_retry(user_retry, address_retry)
    if retry_after is None:
        return None
    return _answer(
        429,
        {"error": "rate_limited"},
        extra_headers={"Retry-After": str(retry_after)},
    )


def _max_retry(first: int | None, second: int | None) -> int | None:
    values = [item for item in (first, second) if item is not None]
    if not values:
        return None
    return max(values)


def _is_json_content_type(value: str | None) -> bool:
    if value is None or value == "":
        return False
    media = value.split(";", 1)[0].strip().lower()
    return media == "application/json"


async def _read_capped_body(request: Request) -> bytes | None:
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > _BODY_CAP:
                return None
        except ValueError:
            return None
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > _BODY_CAP:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def _answer(
    status: int,
    content: dict[str, str],
    extra_headers: dict[str, str] | None = None,
) -> JSONResponse:
    headers = dict(_NO_STORE)
    if extra_headers:
        headers.update(extra_headers)
    return JSONResponse(status_code=status, content=content, headers=headers)
