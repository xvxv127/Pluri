import json
import logging
import re

import pytest
from httpx import ASGITransport, AsyncClient

from pluri_api.config import Settings
from pluri_api.main import create_app

_UUID = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)


@pytest.fixture
def app():
    return create_app(
        Settings(
            app_version="0.1.0",
            cors_origins="http://localhost:3000",
            pluri_supabase_issuer="https://example.supabase.co/auth/v1",
            pluri_supabase_jwks_url=(
                "https://example.supabase.co/auth/v1/.well-known/jwks.json"
            ),
        )
    )


@pytest.fixture
async def client(app):
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


async def test_health(client) -> None:
    response = await client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": "0.1.0"}


async def test_ready(client) -> None:
    response = await client.get("/health/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_request_id_is_returned(client, caplog) -> None:
    caplog.set_level(logging.INFO, logger="pluri_api.request")
    response = await client.request(
        "GET",
        "/health",
        headers={
            "X-Request-ID": "req-123",
            "Authorization": "Bearer secret-token",
        },
        content=b"secret-body-should-not-be-logged",
    )
    assert response.headers["x-request-id"] == "req-123"
    records = [json.loads(record.message) for record in caplog.records]
    assert records[-1]["request_id"] == "req-123"
    assert records[-1]["method"] == "GET"
    assert records[-1]["path"] == "/health"
    assert records[-1]["status"] == 200
    assert isinstance(records[-1]["duration_ms"], (int, float))
    logged = " ".join(record.message for record in caplog.records)
    assert "secret-token" not in logged
    assert "secret-body-should-not-be-logged" not in logged
    assert "Authorization" not in logged


@pytest.mark.parametrize(
    "hostile",
    [
        "a" * 500,
        "good\nid",
        "bad<script>",
        "has space",
        "line\r\nX-Injected: 1",
    ],
)
async def test_hostile_request_id_is_replaced(client, hostile: str) -> None:
    response = await client.get("/health", headers={"X-Request-ID": hostile})
    request_id = response.headers["x-request-id"]
    assert request_id != hostile
    assert _UUID.fullmatch(request_id)


async def test_unexpected_error_hides_details(client, app) -> None:
    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("super-secret-internal-detail")

    response = await client.get("/boom", headers={"X-Request-ID": "err-1"})
    assert response.status_code == 500
    assert response.json() == {"error": "internal_error", "request_id": "err-1"}
    assert "super-secret-internal-detail" not in response.text
    assert "Traceback" not in response.text
    assert "RuntimeError" not in response.text


async def test_cors_rejects_unlisted_origin(client) -> None:
    rejected = await client.get("/health", headers={"Origin": "https://evil.example"})
    assert rejected.headers.get("access-control-allow-origin") is None

    preflight = await client.options(
        "/health",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert preflight.headers.get("access-control-allow-origin") is None

    allowed = await client.get("/health", headers={"Origin": "http://localhost:3000"})
    assert allowed.headers["access-control-allow-origin"] == "http://localhost:3000"
    assert allowed.headers["access-control-allow-origin"] != "*"


async def test_cors_exposes_retry_after_for_allowed_origin(client) -> None:
    response = await client.get("/health", headers={"Origin": "http://localhost:3000"})
    exposed = response.headers.get("access-control-expose-headers", "")
    names = {part.strip().lower() for part in exposed.split(",") if part.strip()}
    assert "retry-after" in names
    assert response.headers["access-control-allow-origin"] == "http://localhost:3000"
    assert response.headers.get("access-control-allow-credentials") is None


async def test_cors_disallowed_origin_gets_no_cors_headers(client) -> None:
    response = await client.get("/health", headers={"Origin": "https://evil.example"})
    assert response.headers.get("access-control-allow-origin") is None
    assert response.headers.get("access-control-allow-credentials") is None

    preflight = await client.options(
        "/health",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert preflight.headers.get("access-control-allow-origin") is None
    assert preflight.headers.get("access-control-allow-credentials") is None


async def test_cors_never_accepts_wildcard_or_credentials(client) -> None:
    allowed = await client.get("/health", headers={"Origin": "http://localhost:3000"})
    assert allowed.headers.get("access-control-allow-origin") != "*"
    assert allowed.headers.get("access-control-allow-credentials") is None

    wildcard = await client.get("/health", headers={"Origin": "*"})
    assert wildcard.headers.get("access-control-allow-origin") is None
    assert wildcard.headers.get("access-control-allow-credentials") is None
