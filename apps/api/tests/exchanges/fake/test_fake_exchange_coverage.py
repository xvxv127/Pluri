import asyncio
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from pydantic import SecretStr

from pluri_api.config import Settings
from pluri_api.domain.enums import (
    ExchangeEnvironment,
    MarginMode,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionMode,
    PositionSide,
    TimeInForce,
    TpSlStyle,
)
from pluri_api.domain.errors import (
    AuthFailed,
    ExchangeDown,
    ExchangeRejected,
    InsufficientMargin,
    RateLimited,
    TradingError,
    UnknownOutcome,
    ValidationFailed,
)
from pluri_api.domain.models import Instrument, LeverageSetting, OrderIntent
from pluri_api.exchanges.fake import FakeExchangeAdapter, FaultKind, FaultPlan, build_fake_exchange
from pluri_api.exchanges.fake.adapter import _SimulatedTimeout
from pluri_api.exchanges.session import AdapterSession

_WHEN = datetime(2026, 1, 1, tzinfo=UTC)


def _session(account: str = "acct-1", live: bool = False) -> AdapterSession:
    return AdapterSession(
        account_ref=account,
        exchange_code="fake",
        environment=ExchangeEnvironment.LIVE if live else ExchangeEnvironment.TESTNET,
        secrets={"api_key": SecretStr("test-only-secret")},
    )


def _adapter(**options: object) -> FakeExchangeAdapter:
    return build_fake_exchange(True, settings=Settings(environment="test"), **options)


async def _symbol(adapter: FakeExchangeAdapter, name: str = "FAKE-AAA") -> Instrument:
    instruments = await adapter.list_instruments(_session())
    return next(item for item in instruments if item.canonical_symbol == name)


def _intent(instrument: Instrument, **overrides: object) -> OrderIntent:
    payload: dict[str, object] = {
        "client_order_id": "ord-1",
        "instrument": instrument,
        "order_side": OrderSide.BUY,
        "order_type": OrderType.MARKET,
        "quantity": "1",
        "limit_price": None,
        "time_in_force": TimeInForce.IOC,
        "reduce_only": False,
        "leverage": 10,
    }
    payload.update(overrides)
    return OrderIntent.model_validate(payload)


async def test_delay_fault_records_simulated_seconds() -> None:
    slept: list[Decimal] = []

    async def record(seconds: Decimal) -> None:
        slept.append(seconds)

    plan = FaultPlan()
    plan.arm("ping", 1, FaultKind.DELAY, delay_seconds=Decimal("3"))
    adapter = _adapter(fault_plan=plan, sleep=record)
    await adapter.ping(_session())
    assert slept == [Decimal("3")]


async def test_reject_fault() -> None:
    plan = FaultPlan()
    plan.arm("place_order", 1, FaultKind.REJECT, exchange_code="SIMULATED", exchange_text="no")
    adapter = _adapter(fault_plan=plan)
    session = _session()
    instrument = await _symbol(adapter)
    adapter.set_price("FAKE-AAA", Decimal("100"))
    with pytest.raises(ExchangeRejected) as rejected:
        await adapter.place_order(session, _intent(instrument, client_order_id="rej"))
    assert rejected.value.exchange_text == "no"
    assert await adapter.get_order_by_client_id(session, instrument, "rej") is None


async def test_rate_limited_fault() -> None:
    plan = FaultPlan()
    plan.arm("place_order", 1, FaultKind.RATE_LIMITED, retry_after=2)
    adapter = _adapter(fault_plan=plan)
    session = _session()
    instrument = await _symbol(adapter)
    adapter.set_price("FAKE-AAA", Decimal("100"))
    with pytest.raises(RateLimited) as limited:
        await adapter.place_order(session, _intent(instrument, client_order_id="slow"))
    assert limited.value.retry_after == 2
    assert await adapter.get_order_by_client_id(session, instrument, "slow") is None


async def test_exchange_down_fault() -> None:
    plan = FaultPlan()
    plan.arm("place_order", 1, FaultKind.EXCHANGE_DOWN)
    adapter = _adapter(fault_plan=plan)
    session = _session()
    instrument = await _symbol(adapter)
    adapter.set_price("FAKE-AAA", Decimal("100"))
    with pytest.raises(ExchangeDown):
        await adapter.place_order(session, _intent(instrument, client_order_id="down"))
    assert await adapter.get_order_by_client_id(session, instrument, "down") is None


async def test_auth_failed_fault() -> None:
    plan = FaultPlan()
    plan.arm("place_order", 1, FaultKind.AUTH_FAILED)
    adapter = _adapter(fault_plan=plan)
    session = _session()
    instrument = await _symbol(adapter)
    adapter.set_price("FAKE-AAA", Decimal("100"))
    with pytest.raises(AuthFailed):
        await adapter.place_order(session, _intent(instrument, client_order_id="auth"))
    assert await adapter.get_order_by_client_id(session, instrument, "auth") is None


async def test_repeat_after_timeout_returns_the_same_market_order() -> None:
    plan = FaultPlan()
    plan.arm("place_order", 1, FaultKind.TIMEOUT_AFTER_SEND)
    adapter = _adapter(fault_plan=plan)
    session = _session()
    instrument = await _symbol(adapter)
    adapter.set_price("FAKE-AAA", Decimal("100"))
    intent = _intent(instrument, client_order_id="once")
    with pytest.raises(UnknownOutcome):
        await adapter.place_order(session, intent)
    found = await adapter.get_order_by_client_id(session, instrument, "once")
    assert found is not None
    again = await adapter.place_order(session, intent)
    assert again.exchange_order_id == found.exchange_order_id
    assert again.filled_quantity == found.filled_quantity
    fills = await adapter.get_fills(session, _WHEN)
    assert len(fills) == 1
    assert fills[0].client_order_id == "once"
    assert await adapter.get_open_orders(session) == []


async def test_repeat_after_timeout_returns_the_same_resting_limit() -> None:
    plan = FaultPlan()
    plan.arm("place_order", 1, FaultKind.TIMEOUT_AFTER_SEND)
    adapter = _adapter(fault_plan=plan)
    session = _session()
    instrument = await _symbol(adapter)
    adapter.set_price("FAKE-AAA", Decimal("100"))
    intent = _intent(
        instrument,
        client_order_id="rest-once",
        order_type=OrderType.LIMIT,
        limit_price="90",
        time_in_force=TimeInForce.GTC,
    )
    with pytest.raises(UnknownOutcome):
        await adapter.place_order(session, intent)
    found = await adapter.get_order_by_client_id(session, instrument, "rest-once")
    assert found is not None
    assert found.status is OrderStatus.OPEN
    again = await adapter.place_order(session, intent)
    assert again.exchange_order_id == found.exchange_order_id
    assert again.status is OrderStatus.OPEN
    assert await adapter.get_fills(session, _WHEN) == []
    open_orders = await adapter.get_open_orders(session)
    assert [order.client_order_id for order in open_orders] == ["rest-once"]


async def test_maker_and_taker_fees_are_exact() -> None:
    adapter = _adapter(
        initial_balances={"USDC": Decimal("10000")},
        maker_fee_rate=Decimal("-0.0001"),
        taker_fee_rate=Decimal("0.0005"),
    )
    session = _session()
    instrument = await _symbol(adapter)
    adapter.set_price("FAKE-AAA", Decimal("100"))
    await adapter.place_order(session, _intent(instrument, client_order_id="take", leverage=10))
    await adapter.place_order(
        session,
        _intent(
            instrument,
            client_order_id="make",
            order_type=OrderType.LIMIT,
            limit_price="90",
            time_in_force=TimeInForce.GTC,
            leverage=10,
        ),
    )
    adapter.set_price("FAKE-AAA", Decimal("90"))
    fills = await adapter.get_fills(session, _WHEN)
    by_id = {fill.client_order_id: fill for fill in fills}
    assert by_id["take"].is_maker is False
    assert by_id["take"].fee == Decimal("0.05")
    assert by_id["make"].is_maker is True
    assert by_id["make"].fee == Decimal("-0.009")


async def test_missing_order_lookup_returns_none() -> None:
    adapter = _adapter()
    session = _session()
    instrument = await _symbol(adapter)
    assert await adapter.get_order_by_client_id(session, instrument, "never") is None


async def test_stale_lookup_hides_two_reads_then_returns_the_order() -> None:
    plan = FaultPlan()
    plan.arm("get_order_by_client_id", 1, FaultKind.STALE_LOOKUP, stale_lookups=2)
    adapter = _adapter(fault_plan=plan)
    session = _session()
    instrument = await _symbol(adapter)
    adapter.set_price("FAKE-AAA", Decimal("100"))
    await adapter.place_order(session, _intent(instrument, client_order_id="lag"))
    assert await adapter.get_order_by_client_id(session, instrument, "lag") is None
    assert await adapter.get_order_by_client_id(session, instrument, "lag") is None
    found = await adapter.get_order_by_client_id(session, instrument, "lag")
    assert found is not None
    assert found.client_order_id == "lag"


@pytest.mark.parametrize(
    ("label", "error_type"),
    [
        ("unknown", ValidationFailed),
        ("halted", ValidationFailed),
        ("lot", ValidationFailed),
        ("notional", ValidationFailed),
        ("leverage", ValidationFailed),
        ("margin", InsufficientMargin),
    ],
)
async def test_rejected_order_creates_nothing(label: str, error_type: type[TradingError]) -> None:
    session = _session()
    probe = _adapter()
    instrument = await _symbol(probe)
    adapter = probe
    intent_instrument = instrument
    overrides: dict[str, object] = {"client_order_id": f"bad-{label}"}
    if label == "unknown":
        intent_instrument = instrument.model_copy(
            update={"canonical_symbol": "FAKE-ZZZ", "venue_symbol": "FAKE-ZZZ"}
        )
    elif label == "halted":
        intent_instrument = instrument.model_copy(
            update={
                "canonical_symbol": "FAKE-DDD",
                "venue_symbol": "FAKE-DDD",
                "api_tradable": False,
            }
        )
        adapter = _adapter(instruments=[instrument, intent_instrument])
    elif label == "lot":
        overrides["quantity"] = "1.0005"
    elif label == "notional":
        overrides["quantity"] = "0.001"
    elif label == "leverage":
        overrides["leverage"] = 51
    elif label == "margin":
        adapter = _adapter(initial_balances={"USDC": Decimal("10")})
        overrides["leverage"] = 1
    adapter.set_price("FAKE-AAA", Decimal("100"))
    if label == "halted":
        adapter.set_price("FAKE-DDD", Decimal("100"))
    with pytest.raises(error_type):
        await adapter.place_order(session, _intent(intent_instrument, **overrides))
    assert await adapter.get_order_by_client_id(session, instrument, f"bad-{label}") is None


async def test_fault_on_the_second_place_order_only() -> None:
    plan = FaultPlan()
    plan.arm("place_order", 2, FaultKind.REJECT, exchange_text="second")
    adapter = _adapter(fault_plan=plan)
    session = _session()
    instrument = await _symbol(adapter)
    adapter.set_price("FAKE-AAA", Decimal("100"))
    first = await adapter.place_order(session, _intent(instrument, client_order_id="n1"))
    assert first.status is OrderStatus.FILLED
    with pytest.raises(ExchangeRejected):
        await adapter.place_order(session, _intent(instrument, client_order_id="n2"))
    third = await adapter.place_order(session, _intent(instrument, client_order_id="n3"))
    assert third.status is OrderStatus.FILLED
    assert await adapter.get_order_by_client_id(session, instrument, "n2") is None


async def test_hedge_close_leaves_the_other_side() -> None:
    adapter = _adapter(position_mode=PositionMode.HEDGE)
    session = _session()
    instrument = await _symbol(adapter)
    adapter.set_price("FAKE-AAA", Decimal("100"))
    await adapter.place_order(session, _intent(instrument, client_order_id="long", leverage=5))
    await adapter.place_order(
        session,
        _intent(instrument, client_order_id="short", order_side=OrderSide.SELL, leverage=5),
    )
    with pytest.raises(ValidationFailed, match="reduce_only"):
        await adapter.place_order(
            session,
            _intent(
                instrument,
                client_order_id="too-big",
                order_side=OrderSide.SELL,
                quantity="2",
                reduce_only=True,
                leverage=5,
            ),
        )
    positions = await adapter.get_positions(session)
    assert {pos.side: pos.size for pos in positions} == {
        PositionSide.LONG: Decimal("1"),
        PositionSide.SHORT: Decimal("1"),
    }
    closed = await adapter.close_position(
        session,
        instrument,
        None,
        "close-long",
        PositionSide.LONG,
    )
    assert closed.status is OrderStatus.FILLED
    left = await adapter.get_positions(session)
    assert len(left) == 1
    assert left[0].side is PositionSide.SHORT
    assert left[0].size == Decimal("1")


async def test_cancel_all_returns_every_open_order() -> None:
    adapter = _adapter()
    session = _session()
    instrument = await _symbol(adapter)
    adapter.set_price("FAKE-AAA", Decimal("100"))
    await adapter.place_order(
        session,
        _intent(
            instrument,
            client_order_id="a",
            order_type=OrderType.LIMIT,
            limit_price="90",
            time_in_force=TimeInForce.GTC,
        ),
    )
    await adapter.place_order(
        session,
        _intent(
            instrument,
            client_order_id="b",
            order_type=OrderType.LIMIT,
            limit_price="80",
            time_in_force=TimeInForce.GTC,
        ),
    )
    cancelled = await adapter.cancel_all(session, instrument)
    assert {item.client_order_id: item.outcome.value for item in cancelled.items} == {
        "a": "CANCELLED",
        "b": "CANCELLED",
    }
    assert await adapter.get_open_orders(session) == []


async def test_get_leverage_defaults_then_follows_set_leverage() -> None:
    adapter = _adapter()
    session = _session()
    instrument = await _symbol(adapter)
    first = await adapter.get_leverage(session, instrument)
    assert first == LeverageSetting(leverage=1, margin_mode=MarginMode.CROSS)
    await adapter.set_leverage(session, instrument, 4, MarginMode.CROSS)
    stored = await adapter.get_leverage(session, instrument)
    assert stored == LeverageSetting(leverage=4, margin_mode=MarginMode.CROSS)


async def test_get_leverage_fault_raises_the_armed_error() -> None:
    plan = FaultPlan()
    plan.arm("get_leverage", 1, FaultKind.EXCHANGE_DOWN)
    adapter = _adapter(fault_plan=plan)
    session = _session()
    instrument = await _symbol(adapter)
    with pytest.raises(ExchangeDown):
        await adapter.get_leverage(session, instrument)


async def test_set_leverage_updates_and_rejects_above_max() -> None:
    adapter = _adapter()
    session = _session()
    instrument = await _symbol(adapter)
    adapter.set_price("FAKE-AAA", Decimal("100"))
    with pytest.raises(ValidationFailed, match="maximum"):
        await adapter.set_leverage(session, instrument, 51, MarginMode.CROSS)
    await adapter.set_leverage(session, instrument, 4, MarginMode.CROSS)
    await adapter.place_order(session, _intent(instrument, client_order_id="lev", leverage=None))
    positions = await adapter.get_positions(session)
    assert positions[0].leverage == 4


async def test_set_tp_sl_returns_no_separate_orders() -> None:
    adapter = _adapter()
    session = _session()
    instrument = await _symbol(adapter)
    assert adapter.capabilities.tp_sl_style is TpSlStyle.ATTACHED_TO_ORDER
    created = await adapter.set_tp_sl(
        session,
        instrument,
        Decimal("120"),
        Decimal("80"),
    )
    assert created == []
    assert await adapter.get_open_orders(session) == []


async def test_get_funding_payments_is_empty() -> None:
    adapter = _adapter()
    session = _session()
    await _symbol(adapter)
    assert await adapter.get_funding_payments(session, _WHEN) == []


async def test_aclose_makes_later_calls_fail() -> None:
    adapter = _adapter()
    session = _session()
    await adapter.aclose()
    await adapter.aclose()
    with pytest.raises(TradingError):
        await adapter.ping(session)


def test_map_error_translates_each_low_level_failure() -> None:
    adapter = _adapter()
    timeout = adapter.map_error(TimeoutError("late"))
    lost = adapter.map_error(ConnectionError("lost"))
    simulated = adapter.map_error(_SimulatedTimeout())
    assert isinstance(timeout, UnknownOutcome)
    assert isinstance(lost, UnknownOutcome)
    assert isinstance(simulated, UnknownOutcome)
    original = ValidationFailed("bad")
    assert adapter.map_error(original) is original
    other = adapter.map_error(RuntimeError("odd"))
    assert type(other) is TradingError
    with pytest.raises(asyncio.CancelledError):
        adapter.map_error(asyncio.CancelledError())


async def test_open_orders_fills_and_positions_match_the_book() -> None:
    plan = FaultPlan()
    plan.arm("place_order", 2, FaultKind.PARTIAL_FILL, fill_fraction=Decimal("0.5"))
    adapter = _adapter(fault_plan=plan)
    session = _session()
    instrument = await _symbol(adapter)
    adapter.set_price("FAKE-AAA", Decimal("100"))
    await adapter.place_order(session, _intent(instrument, client_order_id="filled"))
    partial = await adapter.place_order(
        session,
        _intent(
            instrument,
            client_order_id="partial",
            order_type=OrderType.LIMIT,
            limit_price="100",
            time_in_force=TimeInForce.GTC,
        ),
    )
    assert partial.status is OrderStatus.PARTIALLY_FILLED
    await adapter.place_order(
        session,
        _intent(
            instrument,
            client_order_id="resting",
            order_type=OrderType.LIMIT,
            limit_price="90",
            time_in_force=TimeInForce.GTC,
        ),
    )
    await adapter.place_order(
        session,
        _intent(
            instrument,
            client_order_id="cancelled",
            order_type=OrderType.LIMIT,
            limit_price="80",
            time_in_force=TimeInForce.GTC,
        ),
    )
    await adapter.cancel_order(session, instrument, "cancelled")
    open_ids = {order.client_order_id for order in await adapter.get_open_orders(session)}
    assert open_ids == {"partial", "resting"}
    fills = await adapter.get_fills(session, _WHEN)
    by_client: dict[str, Decimal] = {}
    for fill in fills:
        client_id = fill.client_order_id
        assert client_id is not None
        by_client[client_id] = fill.quantity
    assert by_client == {
        "filled": Decimal("1"),
        "partial": Decimal("0.5"),
    }
    positions = await adapter.get_positions(session)
    assert len(positions) == 1
    assert positions[0].side is PositionSide.LONG
    assert positions[0].size == Decimal("1.5")
    assert positions[0].entry_price == Decimal("100")


_SESSION_METHODS = [
    "validate_credentials",
    "ping",
    "list_instruments",
    "get_balances",
    "get_positions",
    "get_open_orders",
    "get_leverage",
    "get_order_by_client_id",
    "get_order_by_venue_id",
    "get_fills",
    "get_funding_payments",
    "place_order",
    "cancel_order",
    "cancel_all",
    "close_position",
    "set_leverage",
    "set_tp_sl",
    "subscribe_private",
]


async def _call_live(
    adapter: FakeExchangeAdapter,
    session: AdapterSession,
    instrument: Instrument,
    method: str,
) -> None:
    intent = _intent(instrument, client_order_id="live-order")
    if method == "validate_credentials":
        await adapter.validate_credentials(session)
    elif method == "ping":
        await adapter.ping(session)
    elif method == "list_instruments":
        await adapter.list_instruments(session)
    elif method == "get_balances":
        await adapter.get_balances(session)
    elif method == "get_positions":
        await adapter.get_positions(session)
    elif method == "get_open_orders":
        await adapter.get_open_orders(session)
    elif method == "get_leverage":
        await adapter.get_leverage(session, instrument)
    elif method == "get_order_by_client_id":
        await adapter.get_order_by_client_id(session, instrument, "missing")
    elif method == "get_order_by_venue_id":
        await adapter.get_order_by_venue_id(session, instrument, "missing")
    elif method == "get_fills":
        await adapter.get_fills(session, _WHEN)
    elif method == "get_funding_payments":
        await adapter.get_funding_payments(session, _WHEN)
    elif method == "place_order":
        await adapter.place_order(session, intent)
    elif method == "cancel_order":
        await adapter.cancel_order(session, instrument, "missing")
    elif method == "cancel_all":
        await adapter.cancel_all(session, instrument)
    elif method == "close_position":
        await adapter.close_position(session, instrument, None, "live-close", None)
    elif method == "set_leverage":
        await adapter.set_leverage(session, instrument, 2, MarginMode.CROSS)
    elif method == "set_tp_sl":
        await adapter.set_tp_sl(session, instrument, None, None)
    elif method == "subscribe_private":
        await anext(adapter.subscribe_private(session))
    else:
        raise AssertionError(method)


@pytest.mark.parametrize("method", _SESSION_METHODS)
async def test_public_methods_reject_a_live_session(method: str) -> None:
    adapter = _adapter()
    instrument = await _symbol(adapter)
    with pytest.raises(AuthFailed):
        await _call_live(adapter, _session(live=True), instrument, method)
