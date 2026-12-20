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
    OrderType,
    PositionSide,
    TimeInForce,
)
from pluri_api.domain.models import Instrument, Position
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
) -> GuardrailPreflightChecker:
    return GuardrailPreflightChecker(
        prices or _Prices(),
        positions or _Positions(),
        config,
        clock or _Clock(),
    )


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
