"""Order submit and status routes. Fake JWKS. No network."""

from __future__ import annotations

from decimal import Decimal
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from tests.engine.helpers import default_instrument
from tests.test_auth import _NOW, _claims, _Ec, _sign_es256
from tests.test_auth_wiring import _JWKS_URL, _Clock, _JwksState

from pluri_api.config import Settings
from pluri_api.credentials.store import CredentialMetadata
from pluri_api.domain.enums import AccountStatus, ExchangeEnvironment
from pluri_api.engine.memory_repository import InMemoryEngineRepository
from pluri_api.main import create_app
from pluri_api.markets.service import MarketDataUnavailable, MarketRow, MarketSnapshot
from pluri_api.orders.plan import OrderRequestDraft
from pluri_api.orders.service import OrderPlanner, OrderStatusView, OrderSubmitter, SubmitResult

_ISSUER = "https://example.supabase.co/auth/v1"
_ACCOUNT = UUID("00000000-0000-4000-8000-00000000000a")
_ACCOUNT_B = UUID("00000000-0000-4000-8000-00000000000b")
_HIDDEN_REF = "acct-secret-ref"
_HIDDEN_FINGERPRINT = "feedc0de"
_HIDDEN_CREDENTIAL = UUID("00000000-0000-4000-8000-0000000000aa")
_HIDDEN_ADDRESS = "0x" + ("ab" * 20)
_CLIENT_ORDER = "cli-secret-id"
_REQUEST = UUID("00000000-0000-4000-8000-0000000000cc")
_SUBMIT_FIELDS = {"request_id", "created", "status", "legs"}
_STATUS_FIELDS = {"request_id", "status", "legs"}
_LEG_FIELDS = {"account_id", "label", "quantity", "filled_quantity", "status"}


def _settings() -> Settings:
    return Settings(
        _env_file=None,
        app_version="0.1.0",
        environment="test",
        pluri_supabase_issuer=_ISSUER,
        pluri_supabase_jwks_url=_JWKS_URL,
        pluri_connect_enabled=False,
    )


def _token(ec_key: _Ec, **overrides: object) -> str:
    payload = {
        "aal": "aal2",
        "amr": [{"method": "totp", "timestamp": _NOW - 10}],
        "sub": "user-one",
    }
    payload.update(overrides)
    return _sign_es256(
        ec_key.private,
        {"alg": "ES256", "kid": "ec-1", "typ": "JWT"},
        _claims(**payload),
    )


def _meta(account_id: UUID, label: str) -> CredentialMetadata:
    return CredentialMetadata(
        account_id=account_id,
        account_ref=_HIDDEN_REF + str(account_id)[-1],
        exchange_code="hyperliquid",
        environment=ExchangeEnvironment.TESTNET,
        account_status=AccountStatus.ACTIVE,
        label=label,
        credential_id=_HIDDEN_CREDENTIAL,
        credential_status="ACTIVE",
        fingerprint=_HIDDEN_FINGERPRINT,
        agent_valid_until_ms=None,
    )


class _Market:
    def __init__(self) -> None:
        self.fail = False

    async def snapshot(self) -> MarketSnapshot:
        if self.fail:
            raise MarketDataUnavailable()
        return MarketSnapshot(
            fetched_at_ms=_NOW * 1000,
            markets=(
                MarketRow(
                    exchange_code="hyperliquid",
                    environment="TESTNET",
                    symbol="BTC",
                    size_decimals=3,
                    max_leverage=50,
                    mid=Decimal("100"),
                    oracle=Decimal("100"),
                    tradable=True,
                ),
            ),
            instruments=(default_instrument(),),
        )


class _Reader:
    def __init__(self, rows: list[CredentialMetadata]) -> None:
        self.rows = rows

    async def list_metadata(self, user_id: str) -> list[CredentialMetadata]:
        del user_id
        return list(self.rows)


class _BoomSubmitter:
    async def submit(
        self, user_id: str, request_id: UUID, draft: OrderRequestDraft
    ) -> SubmitResult:
        del request_id, draft
        raise RuntimeError("submit exploded with secret-detail " + user_id)

    async def status(self, user_id: str, request_id: UUID) -> OrderStatusView | None:
        del request_id
        raise RuntimeError("status exploded with secret-detail " + user_id)


def _submitter(market: _Market | None = None) -> OrderSubmitter:
    planner = OrderPlanner(
        market or _Market(),
        _Reader([_meta(_ACCOUNT, "alpha"), _meta(_ACCOUNT_B, "beta")]),
        lambda: _NOW * 1000,
    )
    return OrderSubmitter(planner, InMemoryEngineRepository(), lambda: _NOW * 1000, uuid4)


def _client(
    submitter: object | None = None,
    clock: _Clock | None = None,
) -> tuple[TestClient, _Ec]:
    ec_key = _Ec()
    state = _JwksState({"keys": [ec_key.jwk]})
    app = create_app(
        _settings(),
        jwks_transport=state.transport(),
        clock=clock or _Clock(),
        order_submitter=submitter,  # type: ignore[arg-type]
    )
    return TestClient(app), ec_key


def _body(**overrides: object) -> dict[str, object]:
    values: dict[str, object] = {
        "exchange_code": "hyperliquid",
        "environment": "testnet",
        "symbol": "BTC",
        "side": "BUY",
        "order_type": "MARKET",
        "notional_usd": "100.00",
        "account_ids": [str(_ACCOUNT), str(_ACCOUNT_B)],
        "request_id": str(_REQUEST),
    }
    values.update(overrides)
    return values


def _post(client: TestClient, token: str | None, payload: object | None = None, **kwargs: object):
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    extra = kwargs.pop("headers", None)
    if isinstance(extra, dict):
        headers.update(extra)
    if payload is not None and "content" not in kwargs and "json" not in kwargs:
        kwargs["json"] = payload
    return client.post("/v1/orders", headers=headers, **kwargs)


def _secret_blob(text: str) -> None:
    assert _HIDDEN_REF not in text
    assert _HIDDEN_FINGERPRINT not in text
    assert str(_HIDDEN_CREDENTIAL) not in text
    assert _HIDDEN_ADDRESS not in text
    assert _CLIENT_ORDER not in text
    assert "account_ref" not in text
    assert "fingerprint" not in text
    assert "credential_id" not in text
    assert "client_order_id" not in text


def test_submit_routes_absent_when_not_wired() -> None:
    client, ec_key = _client()
    posted = _post(client, _token(ec_key), _body())
    got = client.get(
        f"/v1/orders/{_REQUEST}",
        headers={"Authorization": f"Bearer {_token(ec_key)}"},
    )
    assert posted.status_code == 404
    assert got.status_code == 404


def test_submit_needs_login() -> None:
    client, ec_key = _client(_submitter())
    missing = _post(client, None, _body())
    aal1 = _post(client, _token(ec_key, aal="aal1"), _body())
    assert missing.status_code == 401
    assert missing.json() == {"error": "unauthorized"}
    assert aal1.status_code == 403
    assert aal1.json() == {"error": "mfa_required"}


def test_submit_happy_path_allowlist_and_status() -> None:
    client, ec_key = _client(_submitter())
    token = _token(ec_key)
    response = _post(client, token, _body())
    assert response.status_code == 202
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert set(body) == _SUBMIT_FIELDS
    assert body["created"] is True
    assert body["status"] == "PENDING"
    assert isinstance(body["legs"][0]["quantity"], str)
    assert isinstance(body["legs"][0]["filled_quantity"], str)
    assert set(body["legs"][0]) == _LEG_FIELDS
    _secret_blob(response.text)
    status = client.get(
        f"/v1/orders/{_REQUEST}",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert status.status_code == 200
    assert set(status.json()) == _STATUS_FIELDS
    assert status.headers["cache-control"] == "no-store"
    _secret_blob(status.text)


def test_submit_bad_body_is_fixed_422() -> None:
    client, ec_key = _client(_submitter())
    payload = _body()
    payload["notional_usd"] = 100
    response = _post(client, _token(ec_key), payload)
    assert response.status_code == 422
    assert response.json() == {"error": "invalid_request"}
    assert "100" not in response.text


def test_submit_too_large_and_wrong_type() -> None:
    client, ec_key = _client(_submitter())
    token = _token(ec_key)
    huge = _post(client, token, content=b"{" + (b"a" * 9000) + b"}")
    wrong = _post(
        client,
        token,
        content=b'{"ok":true}',
        headers={"Content-Type": "text/plain"},
    )
    assert huge.status_code == 413
    assert huge.json() == {"error": "too_large"}
    assert wrong.status_code == 415
    assert wrong.json() == {"error": "unsupported_media_type"}


def test_submit_rate_limit() -> None:
    client, ec_key = _client(_submitter(), clock=_Clock())
    token = _token(ec_key)
    for index in range(20):
        request_id = str(UUID(int=index + 1))
        response = _post(client, token, _body(request_id=request_id))
        assert response.status_code == 202
    blocked = _post(client, token, _body(request_id=str(uuid4())))
    assert blocked.status_code == 429
    assert blocked.json() == {"error": "rate_limited"}


def test_status_rate_limit() -> None:
    client, ec_key = _client(_submitter(), clock=_Clock())
    token = _token(ec_key)
    headers = {"Authorization": f"Bearer {token}"}
    for _ in range(120):
        response = client.get(f"/v1/orders/{uuid4()}", headers=headers)
        assert response.status_code == 404
    blocked = client.get(f"/v1/orders/{uuid4()}", headers=headers)
    assert blocked.status_code == 429


def test_status_unknown_and_malformed_ids_are_identical() -> None:
    client, ec_key = _client(_submitter())
    token = _token(ec_key)
    headers = {"Authorization": f"Bearer {token}"}
    unknown = client.get(f"/v1/orders/{uuid4()}", headers=headers)
    malformed = client.get("/v1/orders/not-a-uuid", headers=headers)
    assert unknown.status_code == 404
    assert malformed.status_code == 404
    assert unknown.json() == {"error": "not_found"}
    assert malformed.json() == unknown.json()


def test_submit_unavailable_and_unexpected_failures_are_fixed() -> None:
    market = _Market()
    market.fail = True
    client, ec_key = _client(_submitter(market))
    unavailable = _post(client, _token(ec_key), _body())
    assert unavailable.status_code == 503
    assert unavailable.json() == {"error": "temporarily_unavailable"}
    boom_client, boom_key = _client(_BoomSubmitter())
    failed = _post(boom_client, _token(boom_key), _body())
    assert failed.status_code == 500
    assert failed.json() == {"error": "internal_error"}
    assert "secret-detail" not in failed.text
    assert "RuntimeError" not in failed.text
    status = boom_client.get(
        f"/v1/orders/{_REQUEST}",
        headers={"Authorization": f"Bearer {_token(boom_key)}"},
    )
    assert status.status_code == 500
    assert status.json() == {"error": "internal_error"}
    assert "secret-detail" not in status.text


def test_plan_not_ok_is_409_without_storing_secrets() -> None:
    client, ec_key = _client(_submitter())
    missing = str(uuid4())
    response = _post(client, _token(ec_key), _body(account_ids=[missing]))
    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "order_not_allowed"
    assert body["accounts"] == [{"account_id": missing, "checks": ["ACCOUNT_NOT_FOUND"]}]
    _secret_blob(response.text)
