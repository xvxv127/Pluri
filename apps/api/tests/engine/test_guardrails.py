"""OPEN-order guardrails. Fake prices and fake positions. No network."""

from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import SecretStr
from tests.engine.helpers import default_instrument

from pluri_api.domain.enums import (
    ExchangeEnvironment,
    MarginMode,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionSide,
    TimeInForce,
)
from pluri_api.domain.models import ExchangeOrder, Instrument, Position
from pluri_api.engine.guardrails import (
    ACCOUNT_EXPOSURE_TOO_LARGE,
    LIMIT_PRICE_TOO_FAR,
    ORDER_TOO_LARGE,
    PRICE_SOURCES_DISAGREE,
    PRICE_STALE,
    PRICE_UNAVAILABLE,
    SLIPPAGE_TOO_WIDE,
    GuardrailConfig,
    GuardrailPreflightChecker,
    ReferencePrices,
)
from pluri_api.engine.presend import CHECK_FAILED
from pluri_api.engine.records import InflightOpenLeg
from pluri_api.engine.specs import OrderSpec
from pluri_api.exchanges.session import AdapterSession

_NOW = 1_000.0
_ORACLE = Decimal("100")
_MID = Decimal("100")


class _Clock:
    def __init__(self, now: float = _NOW) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class _Prices:
    def __init__(self, prices: ReferencePrices | None = None) -> None:
        self.prices = prices or ReferencePrices(_ORACLE, _MID, _NOW)
        self.calls = 0
        self.by_symbol: dict[str, ReferencePrices] = {}

    async def prices_for(self, instrument: Instrument) -> ReferencePrices:
        self.calls += 1
        return self.by_symbol.get(instrument.venue_symbol, self.prices)


class _Positions:
    def __init__(self, items: list[Position] | None = None, *, fail: bool = False) -> None:
        self.items = items or []
        self.fail = fail
        self.calls = 0

    async def get_positions(self, session: AdapterSession) -> list[Position]:
        del session
        self.calls += 1
        if self.fail:
            raise RuntimeError("positions unavailable")
        return list(self.items)


class _OpenOrders:
    def __init__(self, items: list | None = None, *, fail: bool = False) -> None:
        self.items = items or []
        self.fail = fail

    async def get_open_orders(self, session: AdapterSession):
        del session
        if self.fail:
            raise RuntimeError("open orders unavailable")
        return list(self.items)


class _Instruments:
    def __init__(self, items: list[Instrument] | None = None) -> None:
        self.items = items if items is not None else [default_instrument()]

    async def list_instruments(self, session: AdapterSession) -> list[Instrument]:
        del session
        return list(self.items)


class _Inflight:
    def __init__(self, items: list | None = None) -> None:
        self.items = items or []

    async def list_inflight_open_legs(self, exchange_code: str, account_ref: str):
        del exchange_code, account_ref
        return list(self.items)


def _session() -> AdapterSession:
    return AdapterSession(
        account_ref="acct-1",
        exchange_code="fake",
        environment=ExchangeEnvironment.TESTNET,
        secrets={"api_key": SecretStr("test-only-secret")},
    )


def _spec(
    *,
    quantity: Decimal = Decimal("1"),
    limit_price: Decimal | None = Decimal("100"),
    order_type: OrderType = OrderType.LIMIT,
    reduce_only: bool = False,
    max_slippage_bps: int | None = None,
) -> OrderSpec:
    payload: dict[str, object] = {
        "instrument": default_instrument(),
        "order_side": OrderSide.BUY,
        "order_type": order_type,
        "quantity": quantity,
        "limit_price": limit_price,
        "time_in_force": (
            TimeInForce.GTC if order_type is OrderType.LIMIT else TimeInForce.IOC
        ),
        "reduce_only": reduce_only,
    }
    if max_slippage_bps is not None:
        payload["max_slippage_bps"] = max_slippage_bps
    return OrderSpec.model_validate(payload)


def _position(size: Decimal, instrument: Instrument | None = None) -> Position:
    used = instrument if instrument is not None else default_instrument()
    return Position.model_validate(
        {
            "instrument": used,
            "side": PositionSide.LONG,
            "size": size,
            "entry_price": Decimal("100"),
            "mark_price": Decimal("100"),
            "leverage": 5,
            "margin_mode": MarginMode.CROSS,
            "unrealized_pnl": "0",
        }
    )


def _checker(
    prices: _Prices | None = None,
    positions: _Positions | None = None,
    clock: _Clock | None = None,
    config: GuardrailConfig | None = None,
    open_orders: _OpenOrders | None = None,
    instruments: _Instruments | None = None,
    inflight: _Inflight | None = None,
) -> GuardrailPreflightChecker:
    return GuardrailPreflightChecker(
        prices or _Prices(),
        positions or _Positions(),
        config,
        clock or _Clock(),
        open_orders=open_orders or _OpenOrders(),
        instruments=instruments or _Instruments(),
        inflight=inflight or _Inflight(),
    )


_CAP = GuardrailConfig(
    max_order_notional_usd=Decimal("50000"),
    max_account_notional_usd=Decimal("50000"),
)


def _open_order(
    *,
    quantity: Decimal,
    filled: Decimal = Decimal("0"),
    limit_price: Decimal | None = Decimal("100"),
    reduce_only: bool = False,
    symbol: str = "BTC-USD",
) -> ExchangeOrder:
    status = OrderStatus.PARTIALLY_FILLED if filled > 0 else OrderStatus.OPEN
    return ExchangeOrder.model_validate(
        {
            "exchange_order_id": "oid-rest",
            "client_order_id": "resting1",
            "instrument_symbol": symbol,
            "order_side": OrderSide.BUY,
            "order_type": OrderType.LIMIT if limit_price is not None else OrderType.MARKET,
            "reduce_only": reduce_only,
            "limit_price": limit_price,
            "time_in_force": TimeInForce.GTC if limit_price is not None else TimeInForce.IOC,
            "status": status,
            "quantity": quantity,
            "filled_quantity": filled,
            "raw_status": status.value,
        }
    )


def _eth_instrument() -> Instrument:
    payload = default_instrument().model_dump()
    payload["canonical_symbol"] = "ETH-USD"
    payload["venue_symbol"] = "ETH"
    return Instrument.model_validate(payload)


def _inflight_leg(
    quantity: Decimal = Decimal("200"),
    instrument: Instrument | None = None,
) -> InflightOpenLeg:
    from uuid import UUID

    from pluri_api.engine.enums import LegStatus
    from pluri_api.engine.models import Leg

    spec = _spec(quantity=quantity)
    if instrument is not None:
        spec = OrderSpec.model_validate({**spec.model_dump(), "instrument": instrument})
    leg = Leg(
        request_id=UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
        leg_id=UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"),
        account_ref="acct-1",
        exchange_code="fake",
        quantity=quantity,
        status=LegStatus.PENDING,
        filled_quantity=Decimal("0"),
    )
    return InflightOpenLeg(user_id="user-1", leg=leg, spec=spec)


@pytest.mark.asyncio
async def test_order_notional_boundary() -> None:
    inside = await _checker().check(_spec(quantity=Decimal("100")), _session())
    outside = await _checker().check(_spec(quantity=Decimal("100.00000001")), _session())
    assert inside.ok is True
    assert outside.ok is False
    assert outside.reason_code == ORDER_TOO_LARGE


@pytest.mark.asyncio
async def test_account_notional_boundary() -> None:
    positions = _Positions([_position(Decimal("401"))])
    inside = await _checker(positions=positions).check(
        _spec(quantity=Decimal("99")), _session()
    )
    outside = await _checker(positions=_Positions([_position(Decimal("401"))])).check(
        _spec(quantity=Decimal("99.00000001")), _session()
    )
    assert inside.ok is True
    assert outside.reason_code == ACCOUNT_EXPOSURE_TOO_LARGE


@pytest.mark.asyncio
async def test_limit_distance_boundary() -> None:
    # 500 bps of 100 is 5. Exactly 105 passes; just above refuses.
    inside = await _checker().check(_spec(limit_price=Decimal("105")), _session())
    outside = await _checker().check(_spec(limit_price=Decimal("105.0001")), _session())
    assert inside.ok is True
    assert outside.reason_code == LIMIT_PRICE_TOO_FAR


@pytest.mark.asyncio
async def test_source_gap_boundary() -> None:
    inside_prices = _Prices(ReferencePrices(Decimal("100"), Decimal("101"), _NOW))
    outside_prices = _Prices(ReferencePrices(Decimal("100"), Decimal("101.0001"), _NOW))
    inside = await _checker(prices=inside_prices).check(_spec(), _session())
    outside = await _checker(prices=outside_prices).check(_spec(), _session())
    assert inside.ok is True
    assert outside.reason_code == PRICE_SOURCES_DISAGREE


@pytest.mark.asyncio
async def test_price_age_boundary() -> None:
    clock = _Clock(_NOW + 15)
    inside = await _checker(clock=clock).check(_spec(), _session())
    stale = await _checker(clock=_Clock(_NOW + 15.0001)).check(_spec(), _session())
    assert inside.ok is True
    assert stale.reason_code == PRICE_STALE


@pytest.mark.asyncio
async def test_slippage_boundary() -> None:
    inside = await _checker().check(
        _spec(order_type=OrderType.MARKET, limit_price=None, max_slippage_bps=500),
        _session(),
    )
    outside = await _checker().check(
        _spec(order_type=OrderType.MARKET, limit_price=None, max_slippage_bps=501),
        _session(),
    )
    assert inside.ok is True
    assert outside.reason_code == SLIPPAGE_TOO_WIDE


@pytest.mark.asyncio
async def test_missing_or_non_positive_price_is_unavailable() -> None:
    missing = await _checker(prices=_Prices(ReferencePrices(None, _MID, _NOW))).check(
        _spec(), _session()
    )
    zero = await _checker(prices=_Prices(ReferencePrices(Decimal("0"), _MID, _NOW))).check(
        _spec(), _session()
    )
    assert missing.reason_code == PRICE_UNAVAILABLE
    assert zero.reason_code == PRICE_UNAVAILABLE


@pytest.mark.asyncio
async def test_unreadable_positions_refuse() -> None:
    result = await _checker(positions=_Positions(fail=True)).check(_spec(), _session())
    assert result.ok is False
    assert result.reason_code == CHECK_FAILED


@pytest.mark.asyncio
async def test_reduce_only_passes_without_price_or_position_calls() -> None:
    prices = _Prices()
    positions = _Positions(fail=True)
    result = await _checker(prices=prices, positions=positions).check(
        _spec(reduce_only=True, quantity=Decimal("1000")),
        _session(),
    )
    assert result.ok is True
    assert prices.calls == 0
    assert positions.calls == 0


@given(
    quantity=st.decimals(
        min_value=Decimal("100.00000001"),
        max_value=Decimal("1000000"),
        allow_nan=False,
        allow_infinity=False,
        places=8,
    )
)
def test_order_above_cap_never_passes(quantity: Decimal) -> None:
    checker = _checker()
    result = asyncio.run(checker.check(_spec(quantity=quantity), _session()))
    assert result.ok is False
    assert result.reason_code == ORDER_TOO_LARGE


@pytest.mark.asyncio
async def test_resting_order_counts_toward_account_cap() -> None:
    resting = _OpenOrders([_open_order(quantity=Decimal("400"))])
    refused = await _checker(config=_CAP, open_orders=resting).check(
        _spec(quantity=Decimal("200")), _session()
    )
    allowed = await _checker(
        config=_CAP,
        open_orders=_OpenOrders([_open_order(quantity=Decimal("400"), reduce_only=True)]),
    ).check(_spec(quantity=Decimal("200")), _session())
    assert refused.ok is False
    assert refused.reason_code == ACCOUNT_EXPOSURE_TOO_LARGE
    assert allowed.ok is True


@pytest.mark.asyncio
async def test_partly_filled_resting_order_counts_remaining_only() -> None:
    # Remaining 400 * 100 = 40000. A 10000 order sits on the 50000 cap.
    # Counting the original 500 would be 60000 and refuse.
    resting = _OpenOrders(
        [_open_order(quantity=Decimal("500"), filled=Decimal("100"))]
    )
    allowed = await _checker(config=_CAP, open_orders=resting).check(
        _spec(quantity=Decimal("100")), _session()
    )
    refused = await _checker(config=_CAP, open_orders=resting).check(
        _spec(quantity=Decimal("200")), _session()
    )
    assert allowed.ok is True
    assert refused.ok is False
    assert refused.reason_code == ACCOUNT_EXPOSURE_TOO_LARGE


@pytest.mark.asyncio
async def test_unpriceable_resting_order_fails_closed() -> None:
    missing_price = await _checker(
        open_orders=_OpenOrders([_open_order(quantity=Decimal("1"), limit_price=None)])
    ).check(_spec(), _session())
    unknown = await _checker(
        open_orders=_OpenOrders([_open_order(quantity=Decimal("1"), symbol="NOPE")])
    ).check(_spec(), _session())
    unreadable = await _checker(open_orders=_OpenOrders(fail=True)).check(
        _spec(), _session()
    )
    assert missing_price.reason_code == CHECK_FAILED
    assert unknown.reason_code == CHECK_FAILED
    assert unreadable.reason_code == CHECK_FAILED
    assert missing_price.ok is False
    assert unknown.ok is False
    assert unreadable.ok is False


@pytest.mark.asyncio
async def test_inflight_leg_counts_and_bad_price_fails_closed() -> None:
    counted = await _checker(
        config=_CAP, inflight=_Inflight([_inflight_leg(Decimal("400"))])
    ).check(_spec(quantity=Decimal("200")), _session())
    missing_prices = _Prices()
    missing_prices.by_symbol["ETH"] = ReferencePrices(None, _MID, _NOW)
    missing = await _checker(
        prices=missing_prices,
        inflight=_Inflight([_inflight_leg(instrument=_eth_instrument())]),
    ).check(_spec(), _session())
    stale_prices = _Prices()
    stale_prices.by_symbol["ETH"] = ReferencePrices(_ORACLE, _MID, _NOW - 20)
    stale = await _checker(
        prices=stale_prices,
        inflight=_Inflight([_inflight_leg(instrument=_eth_instrument())]),
    ).check(_spec(), _session())
    assert counted.reason_code == ACCOUNT_EXPOSURE_TOO_LARGE
    assert missing.reason_code == PRICE_UNAVAILABLE
    assert stale.reason_code == PRICE_STALE
