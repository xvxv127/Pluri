import logging

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from pluri_api.config import Settings
from pluri_api.request_context import (
    REQUEST_ID_HEADER,
    RequestContextMiddleware,
    resolve_request_id,
)
from pluri_api.routers.health import health_router


def configure_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("pluri_api.request").setLevel(logging.INFO)


def create_app(settings: Settings | None = None) -> FastAPI:
    configure_logging()
    settings = settings or Settings()
    app = FastAPI(title="Pluri API", version=settings.app_version, debug=False)
    app.add_middleware(RequestContextMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.allowed_origins,
        allow_credentials=False,
        allow_methods=["GET", "OPTIONS"],
        allow_headers=["Accept", "Content-Type", "X-Request-ID"],
    )

    @app.exception_handler(Exception)
    async def unhandled_exception(request: Request, _exc: Exception) -> JSONResponse:
        request_id = getattr(request.state, "request_id", "") or resolve_request_id(None)
        return JSONResponse(
            status_code=500,
            content={"error": "internal_error", "request_id": request_id},
            headers={REQUEST_ID_HEADER: request_id},
        )

    app.include_router(health_router(settings))
    return app


app = create_app()
