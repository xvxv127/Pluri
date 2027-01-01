"""Order preview, submit and status. Auth runs before the body is read."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Protocol
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from pluri_api.auth.guards import AuthDependencies
from pluri_api.auth.models import AuthenticatedUser
from pluri_api.engine.repository import RequestIdConflict, StorageBusy
from pluri_api.markets.service import MarketDataUnavailable
from pluri_api.orders.plan import ACCOUNT_NOT_FOUND, AccountPlan, OrderPlan, OrderRequestDraft
from pluri_api.orders.request import PreviewRequest, SubmitRequest
from pluri_api.orders.service import OrderStatusView, SubmitResult
from pluri_api.rate_limit import SlidingWindowLimiter

_BODY_CAP = 8192
_USER_LIMIT = 30
_SUBMIT_LIMIT = 20
_STATUS_LIMIT = 120
_WINDOW_S = 60
_NO_STORE = {"Cache-Control": "no-store"}


class OrderPlannerLike(Protocol):
    async def preview(self, user_id: str, draft: OrderRequestDraft) -> OrderPlan: ...


class OrderSubmitterLike(Protocol):
    async def submit(
        self, user_id: str, request_id: UUID, draft: OrderRequestDraft
    ) -> SubmitResult: ...

    async def status(self, user_id: str, request_id: UUID) -> OrderStatusView | None: ...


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


def orders_submit_router(
    deps: AuthDependencies,
    submitter: OrderSubmitterLike,
    limiter: SlidingWindowLimiter,
) -> APIRouter:
    router = APIRouter()

    @router.post("/v1/orders")
    async def submit_order(
        request: Request,
        user: AuthenticatedUser = Depends(deps.aal2_user),
    ) -> JSONResponse:
        limited = _rate_limited(
            user.user_id, limiter, f"orders-submit:{user.user_id}", _SUBMIT_LIMIT
        )
        if limited is not None:
            return limited

        if not _is_json_content_type(request.headers.get("content-type")):
            return _answer(415, {"error": "unsupported_media_type"})

        body = await _read_capped_body(request)
        if body is None:
            return _answer(413, {"error": "too_large"})

        try:
            payload = json.loads(body.decode("utf-8"))
            submit_request = SubmitRequest.model_validate(payload)
            draft = submit_request.to_draft()
        except (
            UnicodeDecodeError,
            json.JSONDecodeError,
            ValidationError,
            ValueError,
            RecursionError,
        ):
            return _invalid()

        try:
            result = await submitter.submit(
                user.user_id, submit_request.request_id, draft
            )
        except RequestIdConflict:
            return _answer(409, {"error": "request_id_conflict"})
        except (MarketDataUnavailable, StorageBusy):
            return _answer(503, {"error": "temporarily_unavailable"})
        except Exception:
            return _answer(500, {"error": "internal_error"})

        if result.not_allowed is not None:
            return _answer(
                409,
                {
                    "error": "order_not_allowed",
                    "accounts": [
                        {
                            "account_id": str(item.account_id),
                            "checks": list(item.checks),
                        }
                        for item in result.not_allowed
                    ],
                },
            )
        if result.view is None:
            return _answer(500, {"error": "internal_error"})
        status_body = _public_status(result.view)
        return _answer(
            202,
            {
                "request_id": status_body["request_id"],
                "created": result.created,
                "status": status_body["status"],
                "legs": status_body["legs"],
            },
        )

    @router.get("/v1/orders/{request_id}")
    async def order_status(
        request_id: str,
        user: AuthenticatedUser = Depends(deps.aal2_user),
    ) -> JSONResponse:
        limited = _rate_limited(
            user.user_id, limiter, f"orders-status:{user.user_id}", _STATUS_LIMIT
        )
        if limited is not None:
            return limited
        parsed = _parse_request_id(request_id)
        if parsed is None:
            return _answer(404, {"error": "not_found"})
        try:
            view = await submitter.status(user.user_id, parsed)
        except (MarketDataUnavailable, StorageBusy):
            return _answer(503, {"error": "temporarily_unavailable"})
        except Exception:
            return _answer(500, {"error": "internal_error"})
        if view is None:
            return _answer(404, {"error": "not_found"})
        return _answer(200, _public_status(view))

    return router


def _parse_request_id(value: str) -> UUID | None:
    try:
        return UUID(value)
    except ValueError:
        return None


def _public_status(view: OrderStatusView) -> dict[str, object]:
    return {
        "request_id": str(view.request_id),
        "status": view.status,
        "legs": [
            {
                "account_id": str(leg.account_id),
                "label": leg.label,
                "quantity": _decimal_text(leg.quantity) or "0",
                "filled_quantity": _decimal_text(leg.filled_quantity) or "0",
                "status": leg.status,
            }
            for leg in view.legs
        ],
    }


def _rate_limited(
    user_id: str,
    limiter: SlidingWindowLimiter,
    key: str | None = None,
    limit: int = _USER_LIMIT,
) -> JSONResponse | None:
    retry_after = limiter.hit(
        key if key is not None else f"orders-preview:{user_id}",
        limit,
        _WINDOW_S,
    )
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
