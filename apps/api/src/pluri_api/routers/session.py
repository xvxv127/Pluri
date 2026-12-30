"""Read-only session probe. Returns assurance only."""

from __future__ import annotations

from fastapi import APIRouter, Depends

from pluri_api.auth.guards import AuthDependencies
from pluri_api.auth.models import AuthenticatedUser


def session_router(deps: AuthDependencies) -> APIRouter:
    router = APIRouter()

    @router.get("/v1/session")
    def session(user: AuthenticatedUser = Depends(deps.aal2_user)) -> dict[str, str]:
        del user
        return {"aal": "aal2"}

    return router
