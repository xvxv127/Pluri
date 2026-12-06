from fastapi import APIRouter

from pluri_api.config import Settings


def health_router(settings: Settings) -> APIRouter:
    router = APIRouter()

    @router.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "version": settings.app_version}

    @router.get("/health/ready")
    async def ready() -> dict[str, str]:
        # Will check the database and Redis later.
        return {"status": "ok"}

    return router
