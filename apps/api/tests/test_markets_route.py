"""Market data route. Fake JWKS and fake snapshot. No network."""

from __future__ import annotations

from decimal import Decimal

from fastapi.testclient import TestClient
from tests.test_auth import _NOW, _claims, _Ec, _sign_es256
from tests.test_auth_wiring import _JWKS_URL, _Clock, _JwksState

from pluri_api.config import Settings
from pluri_api.main import create_app
from pluri_api.markets.service import MarketDataUnavailable, MarketRow, MarketSnapshot

_ISSUER = "https://example.supabase.co/auth/v1"
_FIELDS = {
    "exchange_code",
    "environment",
    "symbol",
    "size_decimals",
    "max_leverage",
    "mid",
    "oracle",
    "tradable",
}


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


def _row(**overrides: object) -> MarketRow:
    values: dict[str, object] = {
        "exchange_code": "hyperliquid",
        "environment": "TESTNET",
        "symbol": "BTC",
        "size_decimals": 5,
        "max_leverage": 50,
        "mid": Decimal("100.25"),
        "oracle": Decimal("100.5"),
        "tradable": True,
    }
    values.update(overrides)
    return MarketRow(**values)  # type: ignore[arg-type]


class _StaticMarket:
    def __init__(self, snapshot: MarketSnapshot) -> None:
        self._snapshot = snapshot

    async def snapshot(self) -> MarketSnapshot:
        return self._snapshot


class _UnavailableMarket:
    async def snapshot(self) -> MarketSnapshot:
        raise MarketDataUnavailable()


class _BoomMarket:
    async def snapshot(self) -> MarketSnapshot:
        raise RuntimeError("info exploded with secret-detail")


def _client(
    market: object | None = None,
    clock: _Clock | None = None,
) -> tuple[TestClient, _Ec]:
    ec_key = _Ec()
    state = _JwksState({"keys": [ec_key.jwk]})
    app = create_app(
        _settings(),
        jwks_transport=state.transport(),
        clock=clock or _Clock(),
        market_data=market,  # type: ignore[arg-type]
    )
    return TestClient(app), ec_key


def _get(client: TestClient, token: str | None):
    headers = {}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return client.get("/v1/markets", headers=headers)


def test_markets_route_absent_when_not_wired() -> None:
    client, ec_key = _client()
    response = _get(client, _token(ec_key))
    assert response.status_code == 404


def test_markets_needs_login() -> None:
    snapshot = MarketSnapshot(fetched_at_ms=1, markets=(_row(),))
    client, ec_key = _client(_StaticMarket(snapshot))
    missing = _get(client, None)
    aal1 = _get(client, _token(ec_key, aal="aal1"))
    assert missing.status_code == 401
    assert missing.json() == {"error": "unauthorized"}
    assert aal1.status_code == 403
    assert aal1.json() == {"error": "mfa_required"}


def test_market_fields_are_exact_allowlist_and_decimals_are_strings() -> None:
    snapshot = MarketSnapshot(
        fetched_at_ms=1_700_000_000_000,
        markets=(
            _row(),
            _row(symbol="OLD", mid=None, oracle=None, tradable=False),
        ),
    )
    client, ec_key = _client(_StaticMarket(snapshot))
    response = _get(client, _token(ec_key))
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert set(body) == {"fetched_at_ms", "markets"}
    assert body["fetched_at_ms"] == 1_700_000_000_000
    assert len(body["markets"]) == 2
    first = body["markets"][0]
    assert set(first) == _FIELDS
    assert first["mid"] == "100.25"
    assert first["oracle"] == "100.5"
    assert isinstance(first["mid"], str)
    assert isinstance(first["oracle"], str)
    assert not isinstance(first["mid"], float)
    second = body["markets"][1]
    assert set(second) == _FIELDS
    assert second["tradable"] is False
    assert second["symbol"] == "OLD"
    assert second["mid"] is None
    assert second["oracle"] is None
    assert "100.25" in response.text
    assert response.text.count('"mid":') == 2


def test_unavailable_is_fixed_503() -> None:
    client, ec_key = _client(_UnavailableMarket())
    response = _get(client, _token(ec_key))
    assert response.status_code == 503
    assert response.json() == {"error": "temporarily_unavailable"}
    assert response.headers["cache-control"] == "no-store"
    assert "MarketDataUnavailable" not in response.text


def test_unexpected_failure_is_fixed_500() -> None:
    client, ec_key = _client(_BoomMarket())
    response = _get(client, _token(ec_key))
    assert response.status_code == 500
    assert response.json() == {"error": "internal_error"}
    assert response.headers["cache-control"] == "no-store"
    assert "info exploded" not in response.text
    assert "secret-detail" not in response.text
    assert "RuntimeError" not in response.text


def test_markets_rate_limit_on_thirty_first_call() -> None:
    snapshot = MarketSnapshot(fetched_at_ms=1, markets=(_row(),))
    client, ec_key = _client(_StaticMarket(snapshot), clock=_Clock())
    token = _token(ec_key)
    last = None
    for _ in range(30):
        last = _get(client, token)
        assert last is not None
        assert last.status_code == 200
    thirty_first = _get(client, token)
    assert thirty_first.status_code == 429
    assert thirty_first.json() == {"error": "rate_limited"}
    assert thirty_first.headers["retry-after"]
    assert thirty_first.headers["cache-control"] == "no-store"
