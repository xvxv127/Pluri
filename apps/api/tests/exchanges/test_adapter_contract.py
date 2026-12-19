import inspect
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from pydantic import SecretStr, ValidationError

from pluri_api.domain.enums import (
    ConnectionEventKind,
    CredentialStyle,
    ExchangeEnvironment,
    MarginMode,
    MarketOrderStyle,
    OrderType,
    PositionMode,
    PositionSide,
    RateLimitScope,
    TimeInForce,
    TpSlStyle,
)
from pluri_api.domain.errors import TradingError, ValidationFailed
from pluri_api.domain.models import (
    Balance,
    CancelAllResult,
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
    "credential_style": CredentialStyle.API_KEY_SECRET,
    "withdrawal_permission_detectable": True,
    "requires_kyc_for_trading": False,
    "max_open_orders_per_account": None,
    "matrix_reviewed_on": "2020-01-15",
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

    async def get_order_by_venue_id(
        self,
        session: AdapterSession,
        instrument: Instrument,
        venue_order_id: str,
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
    ) -> CancelAllResult:
        return CancelAllResult(items=[], local_unresolved=False)

    async def close_position(
        self,
        session: AdapterSession,
        instrument: Instrument,
        quantity: Decimal | None,
        client_order_id: str,
        position_side: PositionSide | None = None,
        max_slippage_bps: int | None = None,
    ) -> ExchangeOrder:
        del max_slippage_bps
        if PositionMode.HEDGE in self.capabilities.position_modes and position_side is None:
            raise ValidationFailed("position_side is required in HEDGE mode")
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
        tp_client_order_id: str | None = None,
        sl_client_order_id: str | None = None,
    ) -> list[ExchangeOrder]:
        return []

    async def subscribe_private(self, session: AdapterSession) -> AsyncIterator[AccountEvent]:
        if False:
            yield  # pragma: no cover

    async def aclose(self) -> None:
        return None

    def map_error(self, exc: Exception) -> TradingError:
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
    assert "aclose" in ExchangeAdapter.__abstractmethods__


def test_adapter_cannot_be_instantiated_without_aclose() -> None:
    namespace = {
        name: getattr(TestStubAdapter, name)
        for name in ExchangeAdapter.__abstractmethods__
        if name != "aclose"
    }
    partial = type("PartialAdapter", (ExchangeAdapter,), namespace)
    with pytest.raises(TypeError):
        partial()


def test_map_error_is_synchronous() -> None:
    assert not inspect.iscoroutinefunction(ExchangeAdapter.map_error)
    assert not inspect.iscoroutinefunction(TestStubAdapter.map_error)
    with pytest.raises(NotImplementedError):
        TestStubAdapter().map_error(RuntimeError("venue"))


def test_credential_check_requires_external_account_ref() -> None:
    with pytest.raises(ValidationError):
        CredentialCheck.model_validate(
            {
                "ok": True,
                "withdrawal_permission_detected": None,
                "permissions": [],
                "message": "key can trade",
            }
        )
    check = CredentialCheck.model_validate(
        {
            "ok": True,
            "withdrawal_permission_detected": None,
            "permissions": ["trade"],
            "external_account_ref": "0xabc",
            "message": "key can trade",
        }
    )
    assert check.external_account_ref == "0xabc"


async def test_close_position_in_hedge_mode_requires_a_side() -> None:
    class HedgeStub(TestStubAdapter):
        @property
        def capabilities(self) -> ExchangeCapabilities:
            payload = {**_CAPABILITIES, "position_modes": [PositionMode.HEDGE]}
            return ExchangeCapabilities.model_validate(payload)

    session = AdapterSession(
        account_ref="acct-1",
        exchange_code="stub",
        environment=ExchangeEnvironment.LIVE,
        secrets={},
    )
    instrument = Instrument.model_validate(_INSTRUMENT)
    with pytest.raises(ValidationFailed, match="HEDGE"):
        await HedgeStub().close_position(session, instrument, None, "abc123", None)


def test_registry_starts_empty_and_rejects_bad_registration() -> None:
    assert list_exchanges() == []
    register_adapter("stub", TestStubAdapter)
    assert list_exchanges() == ["stub"]
    assert isinstance(get_adapter("stub"), TestStubAdapter)
    with pytest.raises(ValueError, match="already registered"):
        register_adapter("stub", TestStubAdapter)
    with pytest.raises(ValueError, match="unknown exchange"):
        get_adapter("missing-venue")


def test_capability_sets_are_frozen_and_non_empty() -> None:
    caps = ExchangeCapabilities.model_validate(_CAPABILITIES)
    assert isinstance(caps.supported_order_types, frozenset)
    assert isinstance(caps.supported_time_in_force, frozenset)
    assert isinstance(caps.position_modes, frozenset)
    assert isinstance(caps.margin_modes, frozenset)
    with pytest.raises(AttributeError):
        caps.supported_order_types.add(OrderType.MARKET)  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "field",
    ["supported_order_types", "supported_time_in_force", "position_modes", "margin_modes"],
)
def test_empty_capability_sets_are_rejected(field: str) -> None:
    with pytest.raises(ValidationError):
        ExchangeCapabilities.model_validate({**_CAPABILITIES, field: []})


def test_exchange_code_must_be_a_lowercase_venue_code() -> None:
    with pytest.raises(ValidationError):
        ExchangeCapabilities.model_validate({**_CAPABILITIES, "exchange_code": "Stub"})
    with pytest.raises(ValidationError):
        ExchangeCapabilities.model_validate({**_CAPABILITIES, "exchange_code": "a"})
    with pytest.raises(ValidationError):
        ExchangeCapabilities.model_validate({**_CAPABILITIES, "exchange_code": "9stub"})


def test_capability_validators_accept_consistent_values_and_reject_contradictions() -> None:
    slippage = {
        **_CAPABILITIES,
        "supported_order_types": [OrderType.LIMIT, OrderType.MARKET],
        "market_order_style": MarketOrderStyle.IOC_LIMIT_WITH_SLIPPAGE,
    }
    ExchangeCapabilities.model_validate(slippage)
    with pytest.raises(ValidationError, match="LIMIT"):
        ExchangeCapabilities.model_validate(
            {**slippage, "supported_order_types": [OrderType.MARKET]}
        )

    alo = {
        **_CAPABILITIES,
        "supported_time_in_force": [TimeInForce.GTC, TimeInForce.ALO],
        "supports_post_only": True,
    }
    ExchangeCapabilities.model_validate(alo)
    with pytest.raises(ValidationError, match="ALO"):
        ExchangeCapabilities.model_validate({**_CAPABILITIES, "supports_post_only": True})
    with pytest.raises(ValidationError, match="ALO"):
        ExchangeCapabilities.model_validate({**alo, "supports_post_only": False})

    hedge = {
        **_CAPABILITIES,
        "position_modes": [PositionMode.HEDGE],
        "supports_leverage_per_side": True,
    }
    ExchangeCapabilities.model_validate(hedge)
    with pytest.raises(ValidationError, match="HEDGE"):
        ExchangeCapabilities.model_validate({**_CAPABILITIES, "supports_leverage_per_side": True})


def test_read_only_defaults_to_false() -> None:
    caps = ExchangeCapabilities.model_validate(_CAPABILITIES)
    assert caps.read_only is False
    marked = ExchangeCapabilities.model_validate({**_CAPABILITIES, "read_only": True})
    assert marked.read_only is True


def test_supports_close_position_defaults_to_false() -> None:
    caps = ExchangeCapabilities.model_validate(_CAPABILITIES)
    assert caps.supports_close_position is False
    assert caps.can_close_positions is False


@pytest.mark.parametrize(
    ("supports_close_position", "supports_reduce_only", "read_only", "expected"),
    [
        (False, False, False, False),
        (False, False, True, False),
        (False, True, False, False),
        (False, True, True, False),
        (True, True, False, True),
    ],
)
def test_can_close_positions_truth_table(
    supports_close_position: bool,
    supports_reduce_only: bool,
    read_only: bool,
    expected: bool,
) -> None:
    payload = {
        **_CAPABILITIES,
        "supports_close_position": supports_close_position,
        "supports_reduce_only": supports_reduce_only,
        "read_only": read_only,
    }
    if read_only:
        payload["supports_cancel_all"] = False
        payload["supports_set_leverage"] = False
        payload["supports_tp_sl"] = False
        payload["supports_private_stream"] = False
    caps = ExchangeCapabilities.model_validate(payload)
    assert caps.can_close_positions is expected


@pytest.mark.parametrize(
    "payload, match",
    [
        (
            {
                **_CAPABILITIES,
                "supports_close_position": True,
                "supports_reduce_only": False,
            },
            "supports_reduce_only",
        ),
        (
            {**_CAPABILITIES, "supports_close_position": True, "read_only": True},
            "read-only adapter cannot support trading operations",
        ),
    ],
)
def test_close_position_validators_refuse_bad_combinations(
    payload: dict[str, object],
    match: str,
) -> None:
    with pytest.raises(ValidationError, match=match):
        ExchangeCapabilities.model_validate(payload)


def test_matrix_reviewed_on_cannot_be_in_the_future() -> None:
    tomorrow = date.today() + timedelta(days=1)
    with pytest.raises(ValidationError, match="future"):
        ExchangeCapabilities.model_validate({**_CAPABILITIES, "matrix_reviewed_on": tomorrow})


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
            "instrument_symbol": "BTC-USD",
            "order_side": "BUY",
            "order_type": "LIMIT",
            "reduce_only": False,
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
            "exchange_order_id": "oid-1",
            "instrument_symbol": "BTC-USD",
            "order_side": "BUY",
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
