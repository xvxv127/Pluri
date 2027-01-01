"""Order preview route. Fake JWKS, fake planner. No network."""

from __future__ import annotations

from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from tests.test_auth import _NOW, _claims, _Ec, _sign_es256
from tests.test_auth_wiring import _JWKS_URL, _Clock, _JwksState

from pluri_api.config import Settings
from pluri_api.credentials.store import CredentialMetadata
from pluri_api.domain.enums import AccountStatus, ExchangeEnvironment
from pluri_api.main import create_app
from pluri_api.markets.service import MarketDataUnavailable, MarketRow, MarketSnapshot
from pluri_api.orders.plan import OrderPlan, OrderRequestDraft
from pluri_api.orders.service import OrderPlanner

_ISSUER = "https://example.supabase.co/auth/v1"
_ACCOUNT = UUID("00000000-0000-4000-8000-00000000000a")
_ACCOUNT_B = UUID("00000000-0000-4000-8000-00000000000b")
_HIDDEN_REF = "acct-secret-ref"
_HIDDEN_FINGERPRINT = "feedc0de"
_HIDDEN_CREDENTIAL = UUID("00000000-0000-4000-8000-0000000000aa")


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
        account_ref=_HIDDEN_REF,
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
        )


class _Reader:
    def __init__(self, rows: list[CredentialMetadata]) -> None:
        self.rows = rows

    async def list_metadata(self, user_id: str) -> list[CredentialMetadata]:
        del user_id
        return list(self.rows)


class _BoomPlanner:
    async def preview(self, user_id: str, draft: OrderRequestDraft) -> OrderPlan:
        del draft
        raise RuntimeError("planner exploded with secret-detail " + user_id)


def _planner() -> OrderPlanner:
    return OrderPlanner(
        _Market(),
        _Reader([_meta(_ACCOUNT, "alpha"), _meta(_ACCOUNT_B, "beta")]),
        lambda: _NOW * 1000,
    )


def _client(
    planner: object | None = None,
    clock: _Clock | None = None,
) -> tuple[TestClient, _Ec]:
    ec_key = _Ec()
    state = _JwksState({"keys": [ec_key.jwk]})
    app = create_app(
        _settings(),
        jwks_transport=state.transport(),
        clock=clock or _Clock(),
        order_planner=planner,  # type: ignore[arg-type]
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
    return client.post("/v1/orders/preview", headers=headers, **kwargs)


def test_preview_route_absent_when_not_wired() -> None:
    client, ec_key = _client()
    response = _post(client, _token(ec_key), _body())
    assert response.status_code == 404


def test_preview_needs_login() -> None:
    client, ec_key = _client(_planner())
    missing = _post(client, None, _body())
    aal1 = _post(client, _token(ec_key, aal="aal1"), _body())
    assert missing.status_code == 401
    assert missing.json() == {"error": "unauthorized"}
    assert aal1.status_code == 403
    assert aal1.json() == {"error": "mfa_required"}


def test_preview_happy_path_two_accounts() -> None:
    client, ec_key = _client(_planner())
    response = _post(client, _token(ec_key), _body())
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["ok"] is True
    assert body["symbol"] == "BTC"
    assert body["reference_price"] == "100"
    assert isinstance(body["accounts"][0]["quantity"], str)
    assert isinstance(body["accounts"][0]["estimated_notional"], str)
    assert body["accounts"][0]["checks"] == []
    blob = response.text
    assert _HIDDEN_REF not in blob
    assert _HIDDEN_FINGERPRINT not in blob
    assert str(_HIDDEN_CREDENTIAL) not in blob
    assert "account_ref" not in blob
    assert "fingerprint" not in blob
    assert "credential_id" not in blob


def test_json_number_notional_is_rejected_without_echo() -> None:
    client, ec_key = _client(_planner())
    payload = _body()
    payload["notional_usd"] = 100
    response = _post(client, _token(ec_key), payload)
    assert response.status_code == 422
    assert response.json() == {"error": "invalid_request"}
    assert "100" not in response.text


def test_limit_without_price_and_market_with_price_are_rejected() -> None:
    client, ec_key = _client(_planner())
    limit = _post(
        client,
        _token(ec_key),
        _body(order_type="LIMIT", time_in_force="GTC"),
    )
    market = _post(
        client,
        _token(ec_key),
        _body(limit_price="100"),
    )
    assert limit.status_code == 422
    assert market.status_code == 422
    assert limit.json() == {"error": "invalid_request"}
    assert "limit_price" not in limit.text


def test_more_than_twenty_accounts_are_rejected() -> None:
    client, ec_key = _client(_planner())
    ids = [str(uuid4()) for _ in range(21)]
    response = _post(client, _token(ec_key), _body(account_ids=ids))
    assert response.status_code == 422
    assert response.json() == {"error": "invalid_request"}


def test_unknown_account_is_reported_without_other_data() -> None:
    client, ec_key = _client(_planner())
    missing = str(uuid4())
    response = _post(client, _token(ec_key), _body(account_ids=[missing]))
    account = response.json()["accounts"][0]
    assert account == {
        "account_id": missing,
        "label": None,
        "quantity": "0",
        "estimated_notional": "0",
        "checks": ["ACCOUNT_NOT_FOUND"],
    }


def test_unavailable_market_is_fixed_503() -> None:
    market = _Market()
    market.fail = True
    planner = OrderPlanner(market, _Reader([_meta(_ACCOUNT, "alpha")]), lambda: _NOW * 1000)
    client, ec_key = _client(planner)
    response = _post(client, _token(ec_key), _body(account_ids=[str(_ACCOUNT)]))
    assert response.status_code == 503
    assert response.json() == {"error": "temporarily_unavailable"}
    assert response.headers["cache-control"] == "no-store"


def test_unexpected_failure_is_fixed_500() -> None:
    client, ec_key = _client(_BoomPlanner())
    response = _post(client, _token(ec_key), _body())
    assert response.status_code == 500
    assert response.json() == {"error": "internal_error"}
    assert "planner exploded" not in response.text
    assert "secret-detail" not in response.text
    assert "RuntimeError" not in response.text


def test_preview_rate_limit_on_thirty_first_call() -> None:
    client, ec_key = _client(_planner(), clock=_Clock())
    token = _token(ec_key)
    last = None
    for _ in range(30):
        last = _post(client, token, _body())
        assert last is not None
        assert last.status_code == 200
    thirty_first = _post(client, token, _body())
    assert thirty_first.status_code == 429
    assert thirty_first.json() == {"error": "rate_limited"}
    assert thirty_first.headers["retry-after"]
    assert thirty_first.headers["cache-control"] == "no-store"


def test_invalid_json_is_fixed_422() -> None:
    client, ec_key = _client(_planner())
    response = _post(
        client,
        _token(ec_key),
        content=b"{not-json",
    )
    assert response.status_code == 422
    assert response.json() == {"error": "invalid_request"}
    assert "not-json" not in response.text


_BAD_DECIMALS = (
    "1e-999999999",
    "1E+3",
    "-5",
    "+5",
    "5.",
    ".5",
    "1000000001",
    "0.00000000001",
)


@pytest.mark.parametrize("value", _BAD_DECIMALS)
def test_limit_price_rejects_unbounded_or_non_plain_decimals(value: str) -> None:
    client, ec_key = _client(_planner())
    response = _post(
        client,
        _token(ec_key),
        _body(order_type="LIMIT", time_in_force="GTC", limit_price=value),
    )
    assert response.status_code == 422
    assert response.json() == {"error": "invalid_request"}


@pytest.mark.parametrize("value", _BAD_DECIMALS)
def test_notional_usd_rejects_unbounded_or_non_plain_decimals(value: str) -> None:
    client, ec_key = _client(_planner())
    payload = _body()
    payload["notional_usd"] = value
    response = _post(client, _token(ec_key), payload)
    assert response.status_code == 422
    assert response.json() == {"error": "invalid_request"}


@pytest.mark.parametrize("value", ("100", "0.0000000001", "1000000000"))
def test_limit_price_accepts_plain_decimals_within_bounds(value: str) -> None:
    client, ec_key = _client(_planner())
    response = _post(
        client,
        _token(ec_key),
        _body(order_type="LIMIT", time_in_force="GTC", limit_price=value),
    )
    assert response.status_code == 200
    assert response.json()["ok"] in (True, False)
