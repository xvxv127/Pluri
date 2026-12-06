import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import SecretStr

from pluri_api.config import Settings
from pluri_api.domain.enums import (
    ConnectionEventKind,
    ExchangeEnvironment,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionMode,
    PositionSide,
    TimeInForce,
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
from pluri_api.domain.models import Instrument, OrderIntent
from pluri_api.exchanges import registry as registry_module
from pluri_api.exchanges.fake import (
    FakeExchangeAdapter,
    FaultKind,
    FaultPlan,
    build_fake_exchange,
    register_fake_for_development,
)
from pluri_api.exchanges.registry import list_exchanges
from pluri_api.exchanges.session import AdapterSession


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


async def test_market_buy_and_sell_fill_against_the_book() -> None:
    adapter = _adapter()
    session = _session()
    instrument = await _symbol(adapter)
    adapter.set_price("FAKE-AAA", Decimal("100"), Decimal("2"))
    buy = await adapter.place_order(session, _intent(instrument, client_order_id="buy-1"))
    assert buy.status is OrderStatus.FILLED
    assert buy.average_price == Decimal("101")
    assert buy.raw_status.startswith("FAKE:")
    sell = await adapter.place_order(
        session,
        _intent(
            instrument,
            client_order_id="sell-1",
            order_side=OrderSide.SELL,
            reduce_only=True,
        ),
    )
    assert sell.average_price == Decimal("99")
    assert await adapter.get_positions(session) == []


async def test_limit_order_rests_until_price_crosses() -> None:
    adapter = _adapter()
    session = _session()
    instrument = await _symbol(adapter)
    adapter.set_price("FAKE-AAA", Decimal("100"))
    resting = await adapter.place_order(
        session,
        _intent(
            instrument,
            client_order_id="lim-1",
            order_type=OrderType.LIMIT,
            limit_price="90",
            time_in_force=TimeInForce.GTC,
        ),
    )
    assert resting.status is OrderStatus.OPEN
    assert await adapter.get_positions(session) == []
    adapter.set_price("FAKE-AAA", Decimal("90"))
    filled = await adapter.get_order_by_client_id(session, instrument, "lim-1")
    assert filled is not None
    assert filled.status is OrderStatus.FILLED
    assert filled.average_price == Decimal("90")
    fills = await adapter.get_fills(session, datetime(2020, 1, 1, tzinfo=UTC))
    assert fills[0].is_maker is True


async def test_alo_rejects_a_cross_and_ioc_cancels_the_remainder() -> None:
    adapter = _adapter()
    session = _session()
    instrument = await _symbol(adapter)
    adapter.set_price("FAKE-AAA", Decimal("100"))
    with pytest.raises(ExchangeRejected):
        await adapter.place_order(
            session,
            _intent(
                instrument,
                client_order_id="alo-cross",
                order_type=OrderType.LIMIT,
                limit_price="100",
                time_in_force=TimeInForce.ALO,
            ),
        )
    alo = await adapter.place_order(
        session,
        _intent(
            instrument,
            client_order_id="alo-rest",
            order_type=OrderType.LIMIT,
            limit_price="90",
            time_in_force=TimeInForce.ALO,
        ),
    )
    assert alo.status is OrderStatus.OPEN
    missed = await adapter.place_order(
        session,
        _intent(
            instrument,
            client_order_id="ioc-miss",
            order_type=OrderType.LIMIT,
            limit_price="90",
            time_in_force=TimeInForce.IOC,
        ),
    )
    assert missed.status is OrderStatus.CANCELLED
    assert missed.filled_quantity == 0
    hit = await adapter.place_order(
        session,
        _intent(
            instrument,
            client_order_id="ioc-hit",
            order_type=OrderType.LIMIT,
            limit_price="100",
            time_in_force=TimeInForce.IOC,
        ),
    )
    assert hit.status is OrderStatus.FILLED


async def test_reduce_only_is_rejected_not_clipped() -> None:
    adapter = _adapter()
    session = _session()
    instrument = await _symbol(adapter)
    adapter.set_price("FAKE-AAA", Decimal("100"))
    await adapter.place_order(session, _intent(instrument, client_order_id="open-1"))
    with pytest.raises(ValidationFailed, match="reduce_only"):
        await adapter.place_order(
            session,
            _intent(
                instrument,
                client_order_id="too-big",
                order_side=OrderSide.SELL,
                quantity="2",
                reduce_only=True,
            ),
        )
    positions = await adapter.get_positions(session)
    assert len(positions) == 1
    assert positions[0].size == Decimal("1")


async def test_hedge_close_requires_a_side() -> None:
    adapter = _adapter(position_mode=PositionMode.HEDGE)
    session = _session()
    instrument = await _symbol(adapter)
    adapter.set_price("FAKE-AAA", Decimal("100"))
    await adapter.place_order(session, _intent(instrument, client_order_id="long-1", leverage=5))
    with pytest.raises(ValidationFailed, match="HEDGE"):
        await adapter.close_position(session, instrument, None, "close-1", None)
    closed = await adapter.close_position(
        session,
        instrument,
        None,
        "close-2",
        PositionSide.LONG,
    )
    assert closed.status is OrderStatus.FILLED
    assert await adapter.get_positions(session) == []


async def test_one_way_close_allows_a_missing_side() -> None:
    adapter = _adapter()
    session = _session()
    instrument = await _symbol(adapter)
    adapter.set_price("FAKE-AAA", Decimal("100"))
    await adapter.place_order(session, _intent(instrument, client_order_id="open-1"))
    closed = await adapter.close_position(session, instrument, None, "close-1", None)
    assert closed.status is OrderStatus.FILLED
    assert await adapter.get_positions(session) == []


async def test_margin_and_leverage_are_enforced() -> None:
    adapter = _adapter(initial_balances={"USDC": Decimal("10")})
    session = _session()
    instrument = await _symbol(adapter)
    adapter.set_price("FAKE-AAA", Decimal("100"))
    with pytest.raises(InsufficientMargin):
        await adapter.place_order(session, _intent(instrument, client_order_id="big", leverage=1))
    assert await adapter.get_order_by_client_id(session, instrument, "big") is None
    with pytest.raises(ValidationFailed, match="maximum"):
        await adapter.place_order(session, _intent(instrument, client_order_id="lev", leverage=51))
    unknown = instrument.model_copy(
        update={"canonical_symbol": "FAKE-ZZZ", "venue_symbol": "FAKE-ZZZ"}
    )
    with pytest.raises(ValidationFailed, match="unknown"):
        await adapter.place_order(session, _intent(unknown, client_order_id="missing"))
    halted = instrument.model_copy(
        update={
            "canonical_symbol": "FAKE-DDD",
            "venue_symbol": "FAKE-DDD",
            "api_tradable": False,
        }
    )
    halted_book = _adapter(instruments=[instrument, halted])
    halted_book.set_price("FAKE-DDD", Decimal("100"))
    with pytest.raises(ValidationFailed, match="not tradable"):
        await halted_book.place_order(session, _intent(halted, client_order_id="halted"))


async def test_duplicate_client_order_id_returns_the_same_order() -> None:
    adapter = _adapter()
    session = _session()
    instrument = await _symbol(adapter)
    adapter.set_price("FAKE-AAA", Decimal("100"))
    intent = _intent(instrument, client_order_id="same-1")
    first = await adapter.place_order(session, intent)
    second = await adapter.place_order(session, intent)
    assert second.exchange_order_id == first.exchange_order_id
    assert second.filled_quantity == first.filled_quantity
    assert len(await adapter.get_fills(session, datetime(2020, 1, 1, tzinfo=UTC))) == 1


async def test_pnl_and_balance_follow_the_worked_decimal_example() -> None:
    # Wallet starts at 1000. Buy 1 at 100 with taker fee 0.1% and leverage 10.
    # Fee is 0.1, so the wallet is 999.9 and used margin is 10.
    # Mark 110 adds unrealized 10, so equity is 1009.9.
    # Selling 1 at 110 realizes 10 and pays fee 0.11, leaving wallet 1009.79.
    adapter = _adapter(
        initial_balances={"USDC": Decimal("1000")},
        taker_fee_rate=Decimal("0.001"),
    )
    session = _session()
    instrument = await _symbol(adapter)
    adapter.set_price("FAKE-AAA", Decimal("100"))
    await adapter.place_order(session, _intent(instrument, client_order_id="buy", leverage=10))
    balances = await adapter.get_balances(session)
    assert balances[0].equity == Decimal("999.9")
    assert balances[0].used_margin == Decimal("10")
    assert balances[0].available_margin == Decimal("989.9")
    adapter.set_price("FAKE-AAA", Decimal("110"))
    marked = await adapter.get_positions(session)
    assert marked[0].unrealized_pnl == Decimal("10")
    assert marked[0].entry_price == Decimal("100")
    assert (await adapter.get_balances(session))[0].equity == Decimal("1009.9")
    await adapter.place_order(
        session,
        _intent(instrument, client_order_id="sell", order_side=OrderSide.SELL, leverage=10),
    )
    flat = await adapter.get_balances(session)
    assert flat[0].equity == Decimal("1009.79")
    assert flat[0].used_margin == Decimal("0")
    assert flat[0].available_margin == Decimal("1009.79")
    assert await adapter.get_positions(session) == []


async def test_negative_maker_rebate_increases_the_balance() -> None:
    adapter = _adapter(
        initial_balances={"USDC": Decimal("1000")},
        maker_fee_rate=Decimal("-0.0002"),
    )
    session = _session()
    instrument = await _symbol(adapter)
    adapter.set_price("FAKE-AAA", Decimal("100"))
    await adapter.place_order(
        session,
        _intent(
            instrument,
            client_order_id="maker-1",
            order_type=OrderType.LIMIT,
            limit_price="90",
            time_in_force=TimeInForce.GTC,
            leverage=1,
        ),
    )
    adapter.set_price("FAKE-AAA", Decimal("90"))
    fills = await adapter.get_fills(session, datetime(2020, 1, 1, tzinfo=UTC))
    assert fills[0].is_maker is True
    assert fills[0].fee == Decimal("-0.018")
    equity = (await adapter.get_balances(session))[0].equity
    assert equity == Decimal("1000.018")


async def test_timeout_after_send_keeps_the_order_and_before_send_does_not() -> None:
    after = FaultPlan()
    after.arm("place_order", 1, FaultKind.TIMEOUT_AFTER_SEND)
    adapter = _adapter(fault_plan=after)
    session = _session()
    instrument = await _symbol(adapter)
    adapter.set_price("FAKE-AAA", Decimal("100"))
    with pytest.raises(UnknownOutcome):
        await adapter.place_order(session, _intent(instrument, client_order_id="sent"))
    found = await adapter.get_order_by_client_id(session, instrument, "sent")
    assert found is not None
    assert found.status is OrderStatus.FILLED

    before = FaultPlan()
    before.arm("place_order", 1, FaultKind.TIMEOUT_BEFORE_SEND)
    quiet = _adapter(fault_plan=before)
    quiet.set_price("FAKE-AAA", Decimal("100"))
    other = await _symbol(quiet)
    with pytest.raises(UnknownOutcome):
        await quiet.place_order(session, _intent(other, client_order_id="unsent"))
    assert await quiet.get_order_by_client_id(session, other, "unsent") is None
    assert await quiet.get_open_orders(session) == []


async def test_delay_reject_rate_limit_down_and_auth_faults() -> None:
    slept: list[Decimal] = []

    async def record(seconds: Decimal) -> None:
        slept.append(seconds)

    plan = FaultPlan()
    plan.arm("ping", 1, FaultKind.DELAY, delay_seconds=Decimal("3"))
    plan.arm("place_order", 1, FaultKind.REJECT, exchange_code="SIMULATED", exchange_text="no")
    plan.arm("place_order", 2, FaultKind.RATE_LIMITED, retry_after=2)
    plan.arm("place_order", 3, FaultKind.EXCHANGE_DOWN)
    plan.arm("place_order", 4, FaultKind.AUTH_FAILED)
    adapter = _adapter(fault_plan=plan, sleep=record)
    session = _session()
    instrument = await _symbol(adapter)
    adapter.set_price("FAKE-AAA", Decimal("100"))
    await adapter.ping(session)
    assert slept == [Decimal("3")]
    with pytest.raises(ExchangeRejected) as rejected:
        await adapter.place_order(session, _intent(instrument, client_order_id="r1"))
    assert rejected.value.exchange_text == "no"
    with pytest.raises(RateLimited) as limited:
        await adapter.place_order(session, _intent(instrument, client_order_id="r2"))
    assert limited.value.retry_after == 2
    with pytest.raises(ExchangeDown):
        await adapter.place_order(session, _intent(instrument, client_order_id="r3"))
    with pytest.raises(AuthFailed):
        await adapter.place_order(session, _intent(instrument, client_order_id="r4"))
    outcome = adapter.map_error(TimeoutError("late"))
    assert isinstance(outcome, UnknownOutcome)
    assert isinstance(adapter.map_error(ConnectionError("lost")), UnknownOutcome)
    assert isinstance(adapter.map_error(RuntimeError("odd")), TradingError)
    with pytest.raises(asyncio.CancelledError):
        adapter.map_error(asyncio.CancelledError())


async def test_partial_fill_cancels_market_remainder_and_rests_limit_remainder() -> None:
    plan = FaultPlan()
    plan.arm("place_order", 1, FaultKind.PARTIAL_FILL, fill_fraction=Decimal("0.5"))
    plan.arm("place_order", 2, FaultKind.PARTIAL_FILL, fill_fraction=Decimal("0.5"))
    adapter = _adapter(fault_plan=plan)
    session = _session()
    instrument = await _symbol(adapter)
    adapter.set_price("FAKE-AAA", Decimal("100"))
    market = await adapter.place_order(session, _intent(instrument, client_order_id="part-m"))
    assert market.status is OrderStatus.CANCELLED
    assert market.filled_quantity == Decimal("0.5")
    limit = await adapter.place_order(
        session,
        _intent(
            instrument,
            client_order_id="part-l",
            order_type=OrderType.LIMIT,
            limit_price="100",
            time_in_force=TimeInForce.GTC,
        ),
    )
    assert limit.status is OrderStatus.PARTIALLY_FILLED
    assert limit.filled_quantity == Decimal("0.5")
    assert len(await adapter.get_open_orders(session)) == 1


async def test_cancel_after_fill_race_returns_filled() -> None:
    plan = FaultPlan()
    plan.arm("cancel_order", 1, FaultKind.FILL_BEFORE_CANCEL_RACE)
    adapter = _adapter(fault_plan=plan)
    session = _session()
    instrument = await _symbol(adapter)
    adapter.set_price("FAKE-AAA", Decimal("100"))
    await adapter.place_order(
        session,
        _intent(
            instrument,
            client_order_id="rest",
            order_type=OrderType.LIMIT,
            limit_price="90",
            time_in_force=TimeInForce.GTC,
        ),
    )
    cancelled = await adapter.cancel_order(session, instrument, "rest")
    assert cancelled.status is OrderStatus.FILLED
    assert cancelled.filled_quantity == Decimal("1")


async def test_stale_lookup_hides_an_existing_order() -> None:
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
    assert found.status is OrderStatus.FILLED


def test_production_environment_refuses_the_fake_exchange() -> None:
    settings = Settings(environment="production")
    with pytest.raises(RuntimeError, match="production"):
        build_fake_exchange(True, settings=settings)
    with pytest.raises(RuntimeError, match="production"):
        register_fake_for_development(settings=settings)


async def test_live_session_is_rejected() -> None:
    adapter = _adapter()
    with pytest.raises(AuthFailed):
        await adapter.ping(_session(live=True))
    with pytest.raises(AuthFailed):
        await adapter.get_balances(_session(live=True))


def test_constructor_requires_allow_fake() -> None:
    with pytest.raises(RuntimeError, match="allow_fake"):
        FakeExchangeAdapter(allow_fake=False)


def test_import_does_not_register_the_fake_exchange() -> None:
    assert "fake" not in list_exchanges()
    register_fake_for_development(settings=Settings(environment="test"))
    try:
        assert "fake" in list_exchanges()
    finally:
        registry_module._factories.pop("fake", None)


def test_source_outside_the_fake_package_does_not_import_it() -> None:
    root = Path(__file__).resolve().parents[3] / "src" / "pluri_api"
    for path in root.rglob("*.py"):
        if "fake" in path.parts and "exchanges" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        assert "pluri_api.exchanges.fake" not in text


async def test_private_stream_yields_activity_and_a_gap() -> None:
    adapter = _adapter()
    session = _session()
    instrument = await _symbol(adapter)
    adapter.set_price("FAKE-AAA", Decimal("100"))
    await adapter.place_order(session, _intent(instrument, client_order_id="stream"))
    adapter.inject_disconnect()
    events = [event async for event in adapter.subscribe_private(session)]
    assert any(event.__class__.__name__ == "OrderUpdate" for event in events)
    assert any(event.__class__.__name__ == "FillEvent" for event in events)
    assert any(event.__class__.__name__ == "PositionUpdate" for event in events)
    assert any(event.__class__.__name__ == "BalanceUpdate" for event in events)
    gaps = [event for event in events if event.__class__.__name__ == "ConnectionEvent"]
    assert len(gaps) == 1
    assert gaps[0].kind is ConnectionEventKind.RECONNECTED_WITH_GAP


async def test_results_are_labelled_as_simulated() -> None:
    adapter = _adapter()
    session = _session()
    names = [item.canonical_symbol for item in await adapter.list_instruments(session)]
    assert names == ["FAKE-AAA", "FAKE-BBB", "FAKE-CCC"]
    assert all(name.startswith("FAKE-") for name in names)
    adapter.set_price("FAKE-AAA", Decimal("100"))
    instrument = await _symbol(adapter)
    order = await adapter.place_order(session, _intent(instrument, client_order_id="label"))
    assert order.raw_status.startswith("FAKE:")
    assert order.exchange_order_id is not None
    assert order.exchange_order_id.startswith("FAKE-")
    await adapter.aclose()
