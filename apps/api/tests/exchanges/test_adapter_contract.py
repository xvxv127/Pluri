from collections.abc import AsyncIterator
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from pydantic import SecretStr, ValidationError

from pluri_api.domain.enums import (
    ConnectionEventKind,
    ExchangeEnvironment,
    MarginMode,
    MarketOrderStyle,
    OrderType,
    PositionMode,
    RateLimitScope,
    TimeInForce,
    TpSlStyle,
)
from pluri_api.domain.errors import TradingError
from pluri_api.domain.models import (
    Balance,
    ExchangeOrder,
    Fill,
    FundingPayment,
    Instrument,
    OrderIntent,
    Position,
)
from pluri_api.exchanges.base import CredentialCheck, ExchangeAdapter
from pluri_api.exchanges.capabilities import ExchangeCapabilities
from pluri_api.exchanges.events import (
    AccountEvent,
    BalanceUpdate,
    ConnectionEvent,
    FillEvent,
    OrderUpdate,
    PositionUpdate,
)
from pluri_api.exchanges.rate_limits import RateLimitConfig, RateLimitPolicy
from pluri_api.exchanges.registry import get_adapter, list_exchanges, register_adapter
from pluri_api.exchanges.session import AdapterSession

_INSTRUMENT = {
    "canonical_symbol": "BTC-USD",
    "exchange_code": "stub",
    "venue_symbol": "BTC",
    "tick_size": "0.1",
    "lot_size": "0.001",
    "min_notional": "10",
    "max_leverage": 50,
    "contract_multiplier": "1",
    "margin_asset": "USDC",
    "api_tradable": True,
}

_CAPABILITIES = {
    "exchange_code": "stub",
    "supported_order_types": [OrderType.LIMIT],
    "supported_time_in_force": [TimeInForce.GTC],
    "supports_reduce_only": True,
    "supports_post_only": False,
    "tp_sl_style": TpSlStyle.NONE,
    "position_modes": [PositionMode.ONE_WAY],
    "margin_modes": [MarginMode.CROSS],
    "supports_leverage_per_side": False,
    "supports_client_order_id": True,
    "supports_order_lookup_by_client_id": True,
    "max_orders_per_batch": 1,
    "has_testnet": False,
    "market_order_style": MarketOrderStyle.NATIVE_MARKET,
    "enforce_price_tick_in_engine": True,
    "notes": "contract only",
}


def _limits() -> RateLimitConfig:
    return RateLimitConfig(
        policies=[
            RateLimitPolicy(
                name="rest",
                window_seconds=1,
                max_weight=10,
                scope=RateLimitScope.ACCOUNT,
            )
        ],
        default_request_weights={"ping": 1},
    )


class TestStubAdapter(ExchangeAdapter):
    """In-test double. It does not call a venue and it does not invent market data."""

    @property
    def exchange_code(self) -> str:
        return "stub"

    @property
    def capabilities(self) -> ExchangeCapabilities:
        return ExchangeCapabilities.model_validate(_CAPABILITIES)

    @property
    def rate_limits(self) -> RateLimitConfig:
        return _limits()

    async def validate_credentials(self, session: AdapterSession) -> CredentialCheck:
        raise NotImplementedError

    async def ping(self, session: AdapterSession) -> None:
        return None

    async def list_instruments(self, session: AdapterSession) -> list[Instrument]:
        return []

    async def get_balances(self, session: AdapterSession) -> list[Balance]:
        return []

    async def get_positions(self, session: AdapterSession) -> list[Position]:
        return []

    async def get_open_orders(self, session: AdapterSession) -> list[ExchangeOrder]:
        return []

    async def get_order_by_client_id(
        self,
        session: AdapterSession,
        instrument: Instrument,
        client_order_id: str,
    ) -> ExchangeOrder | None:
        return None

    async def get_fills(self, session: AdapterSession, since: datetime) -> list[Fill]:
        return []

    async def get_funding_payments(
        self,
        session: AdapterSession,
        since: datetime,
    ) -> list[FundingPayment]:
        return []

    async def place_order(self, session: AdapterSession, intent: OrderIntent) -> ExchangeOrder:
        raise NotImplementedError

    async def cancel_order(
        self,
        session: AdapterSession,
        instrument: Instrument,
        client_order_id: str,
    ) -> ExchangeOrder:
        raise NotImplementedError

    async def cancel_all(
        self,
        session: AdapterSession,
        instrument: Instrument | None,
    ) -> list[ExchangeOrder]:
        return []

    async def close_position(
        self,
        session: AdapterSession,
        instrument: Instrument,
        quantity: Decimal | None,
        client_order_id: str,
    ) -> ExchangeOrder:
        raise NotImplementedError

    async def set_leverage(
        self,
        session: AdapterSession,
        instrument: Instrument,
        leverage: int,
        margin_mode: MarginMode,
    ) -> None:
        return None

    async def set_tp_sl(
        self,
        session: AdapterSession,
        instrument: Instrument,
        take_profit: Decimal | None,
        stop_loss: Decimal | None,
    ) -> None:
        return None

    async def subscribe_private(self, session: AdapterSession) -> AsyncIterator[AccountEvent]:
        if False:
            yield  # pragma: no cover

    async def map_error(self, exc: Exception) -> TradingError:
        raise NotImplementedError


def test_exchange_adapter_requires_every_abstract_member() -> None:
    with pytest.raises(TypeError):
        ExchangeAdapter()  # type: ignore[abstract]

    class IncompleteAdapter(ExchangeAdapter):
        pass

    with pytest.raises(TypeError):
        IncompleteAdapter()  # type: ignore[abstract]

    adapter = TestStubAdapter()
    assert adapter.exchange_code == "stub"
    assert "place_order" in ExchangeAdapter.__abstractmethods__
    assert "map_error" in ExchangeAdapter.__abstractmethods__


def test_registry_starts_empty_and_rejects_bad_registration() -> None:
    assert list_exchanges() == []
    register_adapter("stub", TestStubAdapter)
    assert list_exchanges() == ["stub"]
    assert isinstance(get_adapter("stub"), TestStubAdapter)
    with pytest.raises(ValueError, match="already registered"):
        register_adapter("stub", TestStubAdapter)
    with pytest.raises(ValueError, match="unknown exchange"):
        get_adapter("missing-venue")


def test_capabilities_reject_lookup_without_client_order_id() -> None:
    with pytest.raises(ValidationError, match="client order id"):
        ExchangeCapabilities.model_validate(
            {**_CAPABILITIES, "supports_client_order_id": False}
        )
    allowed = ExchangeCapabilities.model_validate(
        {
            **_CAPABILITIES,
            "supports_client_order_id": False,
            "supports_order_lookup_by_client_id": False,
        }
    )
    assert allowed.supports_order_lookup_by_client_id is False
    with pytest.raises(ValidationError):
        ExchangeCapabilities.model_validate({**_CAPABILITIES, "max_orders_per_batch": 0})
    with pytest.raises(ValidationError):
        ExchangeCapabilities.model_validate({**_CAPABILITIES, "notes_extra": "no"})


def test_rate_limit_config_rejects_zero_and_negative_values() -> None:
    with pytest.raises(ValidationError):
        RateLimitPolicy(name="rest", window_seconds=0, max_weight=1, scope=RateLimitScope.IP)
    with pytest.raises(ValidationError):
        RateLimitPolicy(name="rest", window_seconds=1, max_weight=-1, scope=RateLimitScope.IP)
    with pytest.raises(ValidationError):
        RateLimitConfig(policies=[], default_request_weights={"ping": 0})
    with pytest.raises(ValidationError):
        RateLimitConfig(policies=[], default_request_weights={"ping": -3})
    config = _limits()
    assert config.default_request_weights["ping"] == 1


def test_adapter_session_never_reveals_secrets() -> None:
    secret = "vault-key-do-not-leak"
    session = AdapterSession(
        account_ref="acct-1",
        exchange_code="stub",
        environment=ExchangeEnvironment.LIVE,
        secrets={"api_key": SecretStr(secret)},
    )
    assert session.secrets["api_key"].get_secret_value() == secret
    rendered = [
        repr(session),
        str(session),
        repr(session.model_dump()),
        str(session.model_dump()),
        str(session.model_dump(mode="json")),
        session.model_dump_json(),
    ]
    for text in rendered:
        assert secret not in text
    assert session.model_dump()["secrets"] == {"api_key": "**********"}


def _order() -> ExchangeOrder:
    return ExchangeOrder.model_validate(
        {
            "client_order_id": "abc123",
            "status": "OPEN",
            "quantity": "1",
            "filled_quantity": "0",
            "raw_status": "resting",
        }
    )


def _fill() -> Fill:
    return Fill.model_validate(
        {
            "exchange_trade_id": "t-1",
            "client_order_id": "abc123",
            "price": "100",
            "quantity": "0.01",
            "fee": "0.02",
            "fee_asset": "USDC",
            "is_maker": False,
            "timestamp": "2026-12-06T08:00:00Z",
        }
    )


def test_account_events_accept_valid_data_and_reject_extra_fields() -> None:
    when = datetime(2026, 12, 6, 8, 0, tzinfo=UTC)
    order_update = OrderUpdate(order=_order(), timestamp=when)
    assert order_update.order.client_order_id == "abc123"
    fill_event = FillEvent(fill=_fill(), timestamp=when)
    assert fill_event.fill.exchange_trade_id == "t-1"
    instrument = Instrument.model_validate(_INSTRUMENT)
    position = Position.model_validate(
        {
            "instrument": _INSTRUMENT,
            "side": "LONG",
            "size": "0.01",
            "entry_price": "100",
            "mark_price": "110",
            "leverage": 5,
            "margin_mode": "CROSS",
            "unrealized_pnl": "-2.5",
        }
    )
    balance = Balance.model_validate(
        {
            "account_ref": "acct-1",
            "asset": "USDC",
            "equity": "10",
            "available_margin": "4",
            "used_margin": "6",
        }
    )
    assert PositionUpdate(position=position).position.instrument == instrument
    assert BalanceUpdate(balance=balance).balance.asset == "USDC"
    connected = ConnectionEvent(kind=ConnectionEventKind.CONNECTED, message="up")
    assert connected.kind is ConnectionEventKind.CONNECTED
    with pytest.raises(ValidationError):
        OrderUpdate.model_validate({"order": _order().model_dump(), "timestamp": when, "extra": 1})
    with pytest.raises(ValidationError):
        ConnectionEvent.model_validate({"kind": "CONNECTED", "message": "up", "extra": True})
