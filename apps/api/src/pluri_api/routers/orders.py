"""Order preview. Auth runs before the body is read. Nothing is stored or sent."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Protocol

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from pluri_api.auth.guards import AuthDependencies
from pluri_api.auth.models import AuthenticatedUser
from pluri_api.markets.service import MarketDataUnavailable
from pluri_api.orders.plan import ACCOUNT_NOT_FOUND, AccountPlan, OrderPlan, OrderRequestDraft
from pluri_api.orders.request import PreviewRequest
from pluri_api.rate_limit import SlidingWindowLimiter

_BODY_CAP = 8192
_USER_LIMIT = 30
_WINDOW_S = 60
_NO_STORE = {"Cache-Control": "no-store"}


class OrderPlannerLike(Protocol):
    async def preview(self, user_id: str, draft: OrderRequestDraft) -> OrderPlan: ...


def orders_preview_router(
    deps: AuthDependencies,
    planner: OrderPlannerLike,
    limiter: SlidingWindowLimiter,
) -> APIRouter:
    router = APIRouter()

    @router.post("/v1/orders/preview")
    async def preview_order(
        request: Request,
        user: AuthenticatedUser = Depends(deps.aal2_user),
    ) -> JSONResponse:
        limited = _rate_limited(user.user_id, limiter)
        if limited is not None:
            return limited

        if not _is_json_content_type(request.headers.get("content-type")):
            return _invalid()

        body = await _read_capped_body(request)
        if body is None:
            return _answer(413, {"error": "too_large"})

        try:
            payload = json.loads(body.decode("utf-8"))
            preview_request = PreviewRequest.model_validate(payload)
            draft = preview_request.to_draft()
        except (
            UnicodeDecodeError,
            json.JSONDecodeError,
            ValidationError,
            ValueError,
            RecursionError,
        ):
            return _invalid()

        try:
            plan = await planner.preview(user.user_id, draft)
        except MarketDataUnavailable:
            return _answer(503, {"error": "temporarily_unavailable"})
        except Exception:
            return _answer(500, {"error": "internal_error"})

        return _answer(200, _public_plan(plan))

    return router


def _rate_limited(user_id: str, limiter: SlidingWindowLimiter) -> JSONResponse | None:
    retry_after = limiter.hit(f"orders-preview:{user_id}", _USER_LIMIT, _WINDOW_S)
    if retry_after is None:
        return None
    return _answer(
        429,
        {"error": "rate_limited"},
        extra_headers={"Retry-After": str(retry_after)},
    )


def _public_plan(plan: OrderPlan) -> dict[str, object]:
    return {
        "ok": plan.ok,
        "symbol": plan.symbol,
        "side": plan.side.value,
        "order_type": plan.order_type.value,
        "reference_price": _decimal_text(plan.reference_price),
        "fetched_at_ms": plan.fetched_at_ms,
        "accounts": [_public_account(item) for item in plan.accounts],
    }


def _public_account(item: AccountPlan) -> dict[str, object]:
    if item.checks == (ACCOUNT_NOT_FOUND,):
        return {
            "account_id": str(item.account_id),
            "label": None,
            "quantity": "0",
            "estimated_notional": "0",
            "checks": [ACCOUNT_NOT_FOUND],
        }
    return {
        "account_id": str(item.account_id),
        "label": item.label,
        "quantity": _decimal_text(item.quantity) or "0",
        "estimated_notional": _decimal_text(item.estimated_notional) or "0",
        "checks": list(item.checks),
    }


def _decimal_text(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return format(value, "f")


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


def _invalid() -> JSONResponse:
    return _answer(422, {"error": "invalid_request"})


def _answer(
    status: int,
    content: dict[str, object],
    extra_headers: dict[str, str] | None = None,
) -> JSONResponse:
    headers = dict(_NO_STORE)
    if extra_headers:
        headers.update(extra_headers)
    return JSONResponse(status_code=status, content=content, headers=headers)
