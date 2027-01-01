"""Public market snapshot. Auth runs before the snapshot is read."""

from __future__ import annotations

from decimal import Decimal
from typing import Protocol

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from pluri_api.auth.guards import AuthDependencies
from pluri_api.auth.models import AuthenticatedUser
from pluri_api.markets.service import MarketDataUnavailable, MarketRow, MarketSnapshot
from pluri_api.rate_limit import SlidingWindowLimiter

_USER_LIMIT = 30
_WINDOW_S = 60
_NO_STORE = {"Cache-Control": "no-store"}
_MARKET_FIELDS = (
    "exchange_code",
    "environment",
    "symbol",
    "size_decimals",
    "max_leverage",
    "mid",
    "oracle",
    "tradable",
)


class MarketDataLike(Protocol):
    async def snapshot(self) -> MarketSnapshot: ...


def markets_router(
    deps: AuthDependencies,
    market_data: MarketDataLike,
    limiter: SlidingWindowLimiter,
) -> APIRouter:
    router = APIRouter()

    @router.get("/v1/markets")
    async def list_markets(
        user: AuthenticatedUser = Depends(deps.aal2_user),
    ) -> JSONResponse:
        limited = _rate_limited(user.user_id, limiter)
        if limited is not None:
            return limited
        try:
            snapshot = await market_data.snapshot()
        except MarketDataUnavailable:
            return _answer(503, {"error": "temporarily_unavailable"})
        except Exception:
            return _answer(500, {"error": "internal_error"})
        return _answer(
            200,
            {
                "fetched_at_ms": snapshot.fetched_at_ms,
                "markets": [_public_market(row) for row in snapshot.markets],
            },
        )

    return router


def _rate_limited(user_id: str, limiter: SlidingWindowLimiter) -> JSONResponse | None:
    retry_after = limiter.hit(f"markets:{user_id}", _USER_LIMIT, _WINDOW_S)
    if retry_after is None:
        return None
    return _answer(
        429,
        {"error": "rate_limited"},
        extra_headers={"Retry-After": str(retry_after)},
    )


def _public_market(row: MarketRow) -> dict[str, object]:
    payload = {
        "exchange_code": row.exchange_code,
        "environment": row.environment,
        "symbol": row.symbol,
        "size_decimals": row.size_decimals,
        "max_leverage": row.max_leverage,
        "mid": _decimal_text(row.mid),
        "oracle": _decimal_text(row.oracle),
        "tradable": row.tradable,
    }
    return {field: payload[field] for field in _MARKET_FIELDS}


def _decimal_text(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return format(value, "f")


def _answer(
    status: int,
    content: dict[str, object],
    extra_headers: dict[str, str] | None = None,
) -> JSONResponse:
    headers = dict(_NO_STORE)
    if extra_headers:
        headers.update(extra_headers)
    return JSONResponse(status_code=status, content=content, headers=headers)
