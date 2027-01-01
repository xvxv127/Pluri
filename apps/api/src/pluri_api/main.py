import logging
import time
from collections.abc import Callable

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from pluri_api.auth.guards import build_auth_dependencies, install_auth_handlers
from pluri_api.auth.jwks import JwksSource
from pluri_api.auth.settings import require_https_auth_settings
from pluri_api.config import Settings
from pluri_api.rate_limit import SlidingWindowLimiter
from pluri_api.request_context import (
    REQUEST_ID_HEADER,
    RequestContextMiddleware,
    resolve_request_id,
)
from pluri_api.routers.accounts import (
    AccountDisconnectorLike,
    AccountListReaderLike,
    ConnectServiceLike,
    accounts_disconnect_router,
    accounts_list_router,
    connect_router,
)
from pluri_api.routers.health import health_router
from pluri_api.routers.markets import MarketDataLike, markets_router
from pluri_api.routers.orders import (
    OrderPlannerLike,
    OrderSubmitterLike,
    orders_preview_router,
    orders_submit_router,
)
from pluri_api.routers.session import session_router

_AUDIENCE = "authenticated"
_CONNECT_UNAVAILABLE = "connect route is not available"


class ConnectRouteConfigError(RuntimeError):
    """The API cannot start with the connect route in this environment."""

    def __init__(self) -> None:
        super().__init__(_CONNECT_UNAVAILABLE)


def configure_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("pluri_api.request").setLevel(logging.INFO)


def create_app(
    settings: Settings | None = None,
    *,
    jwks_transport: httpx.BaseTransport | None = None,
    clock: Callable[[], int] | None = None,
    connect_service: ConnectServiceLike | None = None,
    account_list_reader: AccountListReaderLike | None = None,
    account_disconnector: AccountDisconnectorLike | None = None,
    market_data: MarketDataLike | None = None,
    order_planner: OrderPlannerLike | None = None,
    order_submitter: OrderSubmitterLike | None = None,
) -> FastAPI:
    configure_logging()
    settings = settings or Settings()
    require_https_auth_settings(
        settings.pluri_supabase_issuer,
        settings.pluri_supabase_jwks_url,
    )
    if settings.environment == "production" and settings.pluri_connect_enabled:
        raise ConnectRouteConfigError()
    now = clock or (lambda: int(time.time()))
    keys = JwksSource(
        settings.pluri_supabase_jwks_url,
        clock=now,
        transport=jwks_transport,
    )
    deps = build_auth_dependencies(
        keys.keys_for,
        settings.pluri_supabase_issuer,
        _AUDIENCE,
        now,
    )
    connect_mounted = settings.pluri_connect_enabled and connect_service is not None
    disconnect_mounted = account_disconnector is not None
    orders_mounted = order_planner is not None or order_submitter is not None
    app = FastAPI(title="Pluri API", version=settings.app_version, debug=False)
    app.add_middleware(RequestContextMiddleware)
    allow_methods = ["GET", "OPTIONS"]
    if connect_mounted or disconnect_mounted or orders_mounted:
        allow_methods = ["GET", "POST", "OPTIONS"]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.allowed_origins,
        allow_credentials=False,
        allow_methods=allow_methods,
        allow_headers=["Accept", "Authorization", "Content-Type", "X-Request-ID"],
        expose_headers=["Retry-After", REQUEST_ID_HEADER],
    )

    install_auth_handlers(app)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(
        _request: Request, _exc: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(status_code=422, content={"error": "invalid_request"})

    @app.exception_handler(Exception)
    async def unhandled_exception(request: Request, _exc: Exception) -> JSONResponse:
        request_id = getattr(request.state, "request_id", "") or resolve_request_id(None)
        return JSONResponse(
            status_code=500,
            content={"error": "internal_error", "request_id": request_id},
            headers={REQUEST_ID_HEADER: request_id},
        )

    app.include_router(health_router(settings))
    app.include_router(session_router(deps))
    if connect_mounted and connect_service is not None:
        app.include_router(connect_router(deps, connect_service, SlidingWindowLimiter(now)))
    if account_list_reader is not None:
        app.include_router(accounts_list_router(deps, account_list_reader))
    if account_disconnector is not None:
        app.include_router(
            accounts_disconnect_router(
                deps, account_disconnector, SlidingWindowLimiter(now)
            )
        )
    if market_data is not None:
        app.include_router(markets_router(deps, market_data, SlidingWindowLimiter(now)))
    if order_planner is not None:
        app.include_router(
            orders_preview_router(deps, order_planner, SlidingWindowLimiter(now))
        )
    if order_submitter is not None:
        app.include_router(
            orders_submit_router(deps, order_submitter, SlidingWindowLimiter(now))
        )
    return app


app = create_app()
