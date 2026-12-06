from datetime import UTC, datetime
from decimal import Decimal

import pytest
from pydantic import SecretStr

from pluri_api.config import Settings
from pluri_api.domain.enums import (
    ConnectionEventKind,
    ExchangeEnvironment,
    OrderSide,
    OrderStatus,
    OrderType,
    TimeInForce,
)
from pluri_api.domain.errors import (
    ExchangeRejected,
    TradingError,
    UnknownOutcome,
    ValidationFailed,
)
from pluri_api.domain.models import Instrument, OrderIntent
from pluri_api.exchanges.events import ConnectionEvent, OrderUpdate
from pluri_api.exchanges.fake import FakeExchangeAdapter, FaultKind, FaultPlan, build_fake_exchange
from pluri_api.exchanges.session import AdapterSession

_WHEN = datetime(2026, 1, 1, tzinfo=UTC)


def _session() -> AdapterSession:
    return AdapterSession(
        account_ref="acct-1",
        exchange_code="fake",
        environment=ExchangeEnvironment.TESTNET,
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


def _limit(instrument: Instrument, client_id: str, price: str, **overrides: object) -> OrderIntent:
    return _intent(
        instrument,
        client_order_id=client_id,
        order_type=OrderType.LIMIT,
        limit_price=price,
        time_in_force=TimeInForce.GTC,
        **overrides,
    )


async def test_close_after_timeout_returns_the_same_filled_order() -> None:
    plan = FaultPlan()
    plan.arm("close_position", 1, FaultKind.TIMEOUT_AFTER_SEND)
    adapter = _adapter(fault_plan=plan)
    session = _session()
    instrument = await _symbol(adapter)
    adapter.set_price("FAKE-AAA", Decimal("100"))
    await adapter.place_order(session, _intent(instrument, client_order_id="open"))
    with pytest.raises(UnknownOutcome):
        await adapter.close_position(session, instrument, None, "close-1", None)
    again = await adapter.close_position(session, instrument, None, "close-1", None)
    assert again.status is OrderStatus.FILLED
    found = await adapter.get_order_by_client_id(session, instrument, "close-1")
    assert found is not None
    assert again.exchange_order_id == found.exchange_order_id
    closes = [
        fill
        for fill in await adapter.get_fills(session, _WHEN)
        if fill.client_order_id == "close-1"
    ]
    assert len(closes) == 1
    assert await adapter.get_positions(session) == []


async def test_same_client_order_id_with_different_parameters_is_rejected() -> None:
    adapter = _adapter()
    session = _session()
    instrument = await _symbol(adapter)
    adapter.set_price("FAKE-AAA", Decimal("100"))
    first = await adapter.place_order(session, _intent(instrument, client_order_id="same"))
    with pytest.raises(ExchangeRejected) as rejected:
        await adapter.place_order(
            session,
            _intent(instrument, client_order_id="same", order_side=OrderSide.SELL),
        )
    assert rejected.value.exchange_code == "SIMULATED"
    assert rejected.value.exchange_text == "duplicate client order id with different parameters"
    again = await adapter.place_order(session, _intent(instrument, client_order_id="same"))
    assert again.exchange_order_id == first.exchange_order_id
    fills = await adapter.get_fills(session, _WHEN)
    assert len(fills) == 1


async def test_second_resting_reduce_only_cancels_when_the_position_is_gone() -> None:
    adapter = _adapter()
    session = _session()
    instrument = await _symbol(adapter)
    adapter.set_price("FAKE-AAA", Decimal("100"))
    await adapter.place_order(session, _intent(instrument, client_order_id="open"))
    await adapter.place_order(
        session,
        _limit(
            instrument,
            "first",
            "110",
            order_side=OrderSide.SELL,
            reduce_only=True,
        ),
    )
    await adapter.place_order(
        session,
        _limit(
            instrument,
            "second",
            "110",
            order_side=OrderSide.SELL,
            reduce_only=True,
        ),
    )
    adapter.set_price("FAKE-AAA", Decimal("110"))
    first = await adapter.get_order_by_client_id(session, instrument, "first")
    second = await adapter.get_order_by_client_id(session, instrument, "second")
    assert first is not None and first.status is OrderStatus.FILLED
    assert second is not None and second.status is OrderStatus.CANCELLED
    assert await adapter.get_positions(session) == []
    events = [event async for event in adapter.subscribe_private(session)]
    cancelled = [
        event
        for event in events
        if isinstance(event, OrderUpdate)
        and event.order.client_order_id == "second"
        and event.order.status is OrderStatus.CANCELLED
    ]
    assert cancelled


async def test_resting_reduce_only_does_not_use_margin() -> None:
    adapter = _adapter(initial_balances={"USDC": Decimal("20")})
    session = _session()
    instrument = await _symbol(adapter)
    adapter.set_price("FAKE-AAA", Decimal("100"))
    await adapter.place_order(
        session,
        _intent(instrument, client_order_id="open", quantity="0.1", leverage=1),
    )
    before = (await adapter.get_balances(session))[0]
    await adapter.place_order(
        session,
        _limit(
            instrument,
            "cover",
            "150",
            quantity="0.1",
            order_side=OrderSide.SELL,
            reduce_only=True,
            leverage=1,
        ),
    )
    after = (await adapter.get_balances(session))[0]
    assert after.used_margin == before.used_margin
    assert after.available_margin == before.available_margin
    extra = await adapter.place_order(
        session,
        _intent(instrument, client_order_id="more", quantity="0.1", leverage=1),
    )
    assert extra.status is OrderStatus.FILLED


async def test_dropped_disconnect_yields_only_the_gap() -> None:
    adapter = _adapter()
    session = _session()
    instrument = await _symbol(adapter)
    adapter.set_price("FAKE-AAA", Decimal("100"))
    await adapter.place_order(session, _intent(instrument, client_order_id="filled"))
    await adapter.place_order(session, _limit(instrument, "resting", "90"))
    adapter.inject_disconnect(drop_events=True)
    events = [event async for event in adapter.subscribe_private(session)]
    assert len(events) == 1
    assert isinstance(events[0], ConnectionEvent)
    assert events[0].kind is ConnectionEventKind.RECONNECTED_WITH_GAP
    open_ids = {order.client_order_id for order in await adapter.get_open_orders(session)}
    assert open_ids == {"resting"}
    fill_ids = {fill.client_order_id for fill in await adapter.get_fills(session, _WHEN)}
    assert fill_ids == {"filled"}


def test_unsupported_fault_kind_names_the_operation() -> None:
    plan = FaultPlan()
    with pytest.raises(ValueError, match="ping") as caught:
        plan.arm("ping", 1, FaultKind.PARTIAL_FILL)
    assert "PARTIAL_FILL" in str(caught.value)


def test_assert_all_consumed_lists_faults_that_never_fired() -> None:
    plan = FaultPlan()
    plan.arm("ping", 1, FaultKind.DELAY)
    plan.arm("place_order", 2, FaultKind.REJECT)
    plan.take("ping", "acct-1")
    with pytest.raises(AssertionError, match="armed faults never fired") as caught:
        plan.assert_all_consumed()
    text = str(caught.value)
    assert "place_order" in text
    assert "REJECT" in text
    assert "ping" not in text
    plan.take("place_order", "acct-1")
    plan.take("place_order", "acct-1")
    plan.assert_all_consumed()


def test_map_error_still_maps_a_generic_failure() -> None:
    adapter = _adapter()
    mapped = adapter.map_error(ValueError("injected"))
    assert type(mapped) is TradingError
    assert mapped.message == "unrecognised exchange failure"


async def test_unexpected_exception_is_an_adapter_bug() -> None:
    adapter = _adapter()

    async def boom(_fault: object) -> None:
        raise ValueError("injected")

    adapter._immediate = boom  # type: ignore[method-assign]
    with pytest.raises(AssertionError, match="fake adapter bug") as caught:
        await adapter.ping(_session())
    assert isinstance(caught.value.__cause__, ValueError)


async def test_exchange_order_id_is_not_the_client_order_id() -> None:
    adapter = _adapter()
    session = _session()
    instrument = await _symbol(adapter)
    adapter.set_price("FAKE-AAA", Decimal("100"))
    first = await adapter.place_order(session, _intent(instrument, client_order_id="client-a"))
    second = await adapter.place_order(session, _intent(instrument, client_order_id="client-b"))
    assert first.exchange_order_id != first.client_order_id
    assert first.exchange_order_id != f"FAKE-{first.client_order_id}"
    assert second.exchange_order_id != first.exchange_order_id
    assert second.exchange_order_id.startswith("FAKE-")


async def test_lookup_with_the_wrong_instrument_is_rejected() -> None:
    adapter = _adapter()
    session = _session()
    instrument = await _symbol(adapter)
    other = await _symbol(adapter, "FAKE-BBB")
    adapter.set_price("FAKE-AAA", Decimal("100"))
    await adapter.place_order(session, _intent(instrument, client_order_id="here"))
    with pytest.raises(ValidationFailed, match="different instrument"):
        await adapter.get_order_by_client_id(session, other, "here")
    assert await adapter.get_order_by_client_id(session, instrument, "missing") is None


async def test_rejected_post_only_leaves_no_order() -> None:
    adapter = _adapter()
    session = _session()
    instrument = await _symbol(adapter)
    adapter.set_price("FAKE-AAA", Decimal("100"))
    before = (await adapter.get_balances(session))[0].available_margin
    with pytest.raises(ExchangeRejected):
        await adapter.place_order(
            session,
            _intent(
                instrument,
                client_order_id="cross",
                order_type=OrderType.LIMIT,
                limit_price="100",
                time_in_force=TimeInForce.ALO,
            ),
        )
    assert await adapter.get_order_by_client_id(session, instrument, "cross") is None
    assert await adapter.get_positions(session) == []
    assert await adapter.get_fills(session, _WHEN) == []
    after = (await adapter.get_balances(session))[0].available_margin
    assert after == before


async def test_partial_fill_below_one_lot_leaves_no_order() -> None:
    plan = FaultPlan()
    plan.arm("place_order", 1, FaultKind.PARTIAL_FILL, fill_fraction=Decimal("0.001"))
    adapter = _adapter(fault_plan=plan)
    session = _session()
    instrument = await _symbol(adapter)
    adapter.set_price("FAKE-AAA", Decimal("100"))
    before = (await adapter.get_balances(session))[0].available_margin
    with pytest.raises(ValidationFailed, match="below one lot"):
        await adapter.place_order(
            session,
            _intent(instrument, client_order_id="tiny", quantity="0.1"),
        )
    assert await adapter.get_order_by_client_id(session, instrument, "tiny") is None
    assert await adapter.get_positions(session) == []
    assert await adapter.get_fills(session, _WHEN) == []
    after = (await adapter.get_balances(session))[0].available_margin
    assert after == before
