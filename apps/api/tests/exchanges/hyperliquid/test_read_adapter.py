"""Read-only Hyperliquid adapter tests. Fixtures only. No network and no private key."""

import asyncio
import copy
import inspect
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from tests.exchanges.hyperliquid.fixture_info import FixtureInfo

from pluri_api.domain.enums import (
    ExchangeEnvironment,
    MarginMode,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionSide,
    TimeInForce,
)
from pluri_api.domain.errors import ExchangeDown, NotSupported, RateLimited, ValidationFailed
from pluri_api.exchanges.hyperliquid import adapter as adapter_module
from pluri_api.exchanges.hyperliquid.adapter import (
    _USER_FILLS_BY_TIME_MAX_ROWS,
    _USER_FILLS_BY_TIME_PAGE_SIZE,
    _USER_FUNDING_MAX_ROWS,
    _USER_FUNDING_PAGE_SIZE,
    HyperliquidAdapter,
    _millis,
)
from pluri_api.exchanges.hyperliquid.info_client import HyperliquidNetwork
from pluri_api.exchanges.hyperliquid.instruments import parse_universe
from pluri_api.exchanges.session import AdapterSession

_ADDRESS = "0x" + "11" * 20
_SINCE = datetime(2020, 1, 1, tzinfo=UTC)


def _session(account_ref: str = "acct-1") -> AdapterSession:
    return AdapterSession(
        account_ref=account_ref,
        exchange_code="hyperliquid",
        environment=ExchangeEnvironment.TESTNET,
        secrets={},
    )


def _adapter(info: FixtureInfo | None = None) -> tuple[HyperliquidAdapter, FixtureInfo]:
    client = info or FixtureInfo()
    return HyperliquidAdapter(HyperliquidNetwork.TESTNET, _ADDRESS, client), client


def _fill(tid: int, when: int, coin: str = "ETH") -> dict[str, object]:
    return {
        "coin": coin,
        "px": "1442.5",
        "sz": "0.0062",
        "side": "B",
        "time": when,
        "startPosition": "0.0",
        "dir": "Open Long",
        "closedPnl": "0.0",
        "hash": f"fill-{tid}",
        "oid": 10,
        "crossed": False,
        "fee": "0.001",
        "tid": tid,
        "feeToken": "USDC",
        "twapId": None,
    }


def test_constructor_has_no_key_like_name() -> None:
    names = [name.lower() for name in inspect.signature(HyperliquidAdapter.__init__).parameters]
    for name in names:
        assert "key" not in name
        assert "secret" not in name
        assert "private" not in name
    adapter, _info = _adapter()
    for name in vars(adapter):
        lowered = name.lower()
        assert "key" not in lowered
        assert "secret" not in lowered
        assert "private" not in lowered
    assert adapter.capabilities.read_only is True
    assert adapter.capabilities.supports_client_order_id is False
    assert adapter.capabilities.supports_order_lookup_by_client_id is False
    assert adapter.capabilities.can_close_positions is False


async def test_equity_is_the_usdc_total_not_the_perps_value() -> None:
    adapter, _info = _adapter()
    balances = await adapter.get_balances(_session())
    assert len(balances) == 1
    assert balances[0].asset == "USDC"
    assert balances[0].equity == Decimal("998.962361")
    assert balances[0].equity != Decimal("1.877641")
    assert balances[0].available_margin is None
    assert balances[0].used_margin == Decimal("0.446183")
    assert balances[0].account_ref == "acct-1"


async def test_eth_position_uses_a_derived_mark_price() -> None:
    adapter, _info = _adapter()
    positions = await adapter.get_positions(_session())
    assert len(positions) == 1
    position = positions[0]
    assert position.instrument.venue_symbol == "ETH"
    assert position.instrument.canonical_symbol == "ETH"
    assert position.side is PositionSide.LONG
    assert position.size == Decimal("0.0062")
    assert position.entry_price == Decimal("1442.5")
    assert position.mark_price == Decimal("8.92366") / Decimal("0.0062")
    assert position.leverage == 20
    assert position.margin_mode is MarginMode.CROSS
    assert position.liquidation_price is None


async def test_open_order_is_mapped_without_a_client_id() -> None:
    adapter, _info = _adapter()
    orders = await adapter.get_open_orders(_session())
    assert len(orders) == 1
    order = orders[0]
    assert order.client_order_id is None
    assert order.instrument_symbol == "BTC"
    assert order.order_side is OrderSide.BUY
    assert order.order_type is OrderType.LIMIT
    assert order.limit_price == Decimal("36646.0")
    assert order.reduce_only is False
    assert order.time_in_force is TimeInForce.GTC
    assert order.created_at == datetime.fromtimestamp(1797511747392 / 1000, UTC)
    assert order.status is OrderStatus.OPEN
    assert order.exchange_order_id == "67322170136"
    assert order.quantity == Decimal("0.00054")
    assert order.filled_quantity == Decimal("0")


async def test_order_lookup_covers_recorded_states_and_an_unresolved_status() -> None:
    info = FixtureInfo()
    triggered = copy.deepcopy(info.order_status["67322170136"])
    assert isinstance(triggered, dict)
    body = triggered["order"]
    assert isinstance(body, dict)
    body["status"] = "triggered"
    info.order_status["67322170199"] = triggered
    canceled = copy.deepcopy(info.order_status["67322170136"])
    assert isinstance(canceled, dict)
    canceled_body = canceled["order"]
    assert isinstance(canceled_body, dict)
    canceled_body["status"] = "canceled"
    info.order_status["80"] = canceled
    rejected = copy.deepcopy(info.order_status["67322170136"])
    assert isinstance(rejected, dict)
    rejected_body = rejected["order"]
    assert isinstance(rejected_body, dict)
    rejected_body["status"] = "minTradeNtlRejected"
    info.order_status["81"] = rejected
    adapter, _info = _adapter(info)
    session = _session()
    instruments = {item.venue_symbol: item for item in await adapter.list_instruments(session)}
    btc = instruments["BTC"]
    eth = instruments["ETH"]
    opened = await adapter.get_order_by_venue_id(session, btc, "67322170136")
    assert opened is not None
    assert opened.status is OrderStatus.OPEN
    assert opened.raw_status == "open"
    filled = await adapter.get_order_by_venue_id(session, eth, "67322215478")
    assert filled is not None
    assert filled.status is OrderStatus.FILLED
    assert filled.order_type is OrderType.MARKET
    assert filled.time_in_force is None
    assert filled.order_side is OrderSide.SELL
    assert filled.client_order_id is None
    other = await adapter.get_order_by_venue_id(session, btc, "67322170199")
    assert other is not None
    assert other.status is OrderStatus.UNKNOWN
    assert other.raw_status == "triggered"
    assert await adapter.get_order_by_venue_id(session, btc, "9000000000001") is None
    cancelled = await adapter.get_order_by_venue_id(session, btc, "80")
    assert cancelled is not None
    assert cancelled.status is OrderStatus.CANCELLED
    rejected_order = await adapter.get_order_by_venue_id(session, btc, "81")
    assert rejected_order is not None
    assert rejected_order.status is OrderStatus.REJECTED
    with pytest.raises(NotSupported) as caught:
        await adapter.get_order_by_client_id(session, btc, "not-mapped")
    assert caught.value.operation == "get_order_by_client_id"


async def test_unknown_coin_refreshes_the_universe_once() -> None:
    info = FixtureInfo()
    state = copy.deepcopy(info.clearinghouse)
    assert isinstance(state, dict)
    positions = state["assetPositions"]
    assert isinstance(positions, list)
    entry = positions[0]
    assert isinstance(entry, dict)
    position = entry["position"]
    assert isinstance(position, dict)
    position["coin"] = "NOTACOIN"
    info.clearinghouse = state
    adapter, client = _adapter(info)
    with pytest.raises(ValidationFailed) as caught:
        await adapter.get_positions(_session())
    assert caught.value.message == "hyperliquid coin is not in the universe: NOTACOIN"
    assert sum(1 for name, _values in client.calls if name == "meta") == 2


async def test_non_unified_account_mode_is_rejected() -> None:
    info = FixtureInfo()
    info.abstraction = "portfolio"
    adapter, _info = _adapter(info)
    with pytest.raises(ValidationFailed) as caught:
        await adapter.get_balances(_session())
    assert caught.value.message == "account mode is not supported yet"


def _full_fill_page(tid: int, when: int) -> list[dict[str, object]]:
    """A venue page of the recorded fill page size. Repeated rows share one trade id."""
    return [_fill(tid, when)] * _USER_FILLS_BY_TIME_PAGE_SIZE


async def test_a_short_fill_page_is_the_last_page() -> None:
    info = FixtureInfo()
    info.fill_pages = [
        [_fill(2, 2_000), _fill(1, 1_000)],
        [_fill(3, 3_000)],
    ]
    adapter, client = _adapter(info)
    fills = await adapter.get_fills(_session(), datetime(1970, 1, 1, tzinfo=UTC))
    assert [fill.exchange_trade_id for fill in fills] == ["1", "2"]
    assert fills[0].is_maker is True
    assert fills[0].client_order_id is None
    assert fills[0].order_side is OrderSide.BUY
    assert sum(1 for name, _values in client.calls if name == "userFillsByTime") == 1


async def test_a_full_page_of_identical_timestamps_is_incomplete() -> None:
    info = FixtureInfo()
    stuck = [_fill(index + 1, 5_000) for index in range(_USER_FILLS_BY_TIME_PAGE_SIZE)]
    info.fill_pages = [stuck, stuck]
    adapter, _client = _adapter(info)
    with pytest.raises(ExchangeDown) as caught:
        await adapter.get_fills(_session(), datetime(1970, 1, 1, tzinfo=UTC))
    assert caught.value.message == "hyperliquid userFillsByTime history is incomplete"


async def test_fill_history_over_the_venue_maximum_is_not_returned() -> None:
    info = FixtureInfo()
    page_count = _USER_FILLS_BY_TIME_MAX_ROWS // _USER_FILLS_BY_TIME_PAGE_SIZE
    info.fill_pages = [
        [
            _fill(page * _USER_FILLS_BY_TIME_PAGE_SIZE + offset + 1, page * 10 + offset)
            for offset in range(_USER_FILLS_BY_TIME_PAGE_SIZE)
        ]
        for page in range(page_count)
    ]
    adapter, client = _adapter(info)
    with pytest.raises(ExchangeDown) as caught:
        await adapter.get_fills(_session(), datetime(1970, 1, 1, tzinfo=UTC))
    expected = (
        "hyperliquid userFillsByTime history exceeds what the venue serves "
        "for the requested range"
    )
    assert caught.value.message == expected
    assert sum(1 for name, _values in client.calls if name == "userFillsByTime") == page_count


async def test_fill_page_cap_does_not_return_a_partial_list() -> None:
    info = FixtureInfo()
    info.fill_pages = [_full_fill_page(index + 1, 1_000 + index) for index in range(20)]
    adapter, client = _adapter(info)
    with pytest.raises(ExchangeDown) as caught:
        await adapter.get_fills(_session(), datetime(1970, 1, 1, tzinfo=UTC))
    assert caught.value.message == "hyperliquid userFillsByTime history is incomplete"
    assert "1" not in caught.value.message
    assert sum(1 for name, _values in client.calls if name == "userFillsByTime") == 20


async def test_a_failing_fill_page_does_not_return_earlier_rows() -> None:
    info = FixtureInfo()
    info.fill_pages = [_full_fill_page(1, 1_000), [_fill(2, 2_000)]]
    info.fail_after["userFillsByTime"] = 1
    adapter, _client = _adapter(info)
    with pytest.raises(ExchangeDown) as caught:
        await adapter.get_fills(_session(), datetime(1970, 1, 1, tzinfo=UTC))
    assert "page failed" not in caught.value.message
    assert caught.value.message == "hyperliquid userFillsByTime history is incomplete"


async def test_rate_limited_history_is_not_rewritten() -> None:
    info = FixtureInfo()
    info.fill_pages = [_full_fill_page(1, 1_000), [_fill(2, 2_000)]]
    info.fail_after["userFillsByTime"] = 1
    info.fail_error = RateLimited("slow down")
    adapter, _client = _adapter(info)
    with pytest.raises(RateLimited) as caught:
        await adapter.get_fills(_session(), datetime(1970, 1, 1, tzinfo=UTC))
    assert caught.value.message == "slow down"


async def test_one_bad_fill_fails_the_whole_history() -> None:
    info = FixtureInfo()
    info.fill_pages = [[{"broken": True}], [_fill(2, 2_000)]]
    adapter, _client = _adapter(info)
    with pytest.raises(ValidationFailed) as caught:
        await adapter.get_fills(_session(), datetime(1970, 1, 1, tzinfo=UTC))
    assert caught.value.message == "hyperliquid userFillsByTime response could not be read"
    assert "broken" not in caught.value.message


async def test_funding_amount_is_negative_when_the_account_pays() -> None:
    adapter, _info = _adapter()
    payments = await adapter.get_funding_payments(_session(), _SINCE)
    assert len(payments) == 1
    assert payments[0].amount == Decimal("-0.000111")
    assert payments[0].instrument_symbol == "ETH"
    assert payments[0].rate == Decimal("0.0000125")


async def test_canonical_symbol_can_differ_from_the_venue_coin(monkeypatch) -> None:
    def shifted(raw: dict[str, object]):
        rows = []
        for row in parse_universe(raw):
            if row.instrument.venue_symbol == "ETH":
                instrument = row.instrument.model_copy(update={"canonical_symbol": "ETH-PERP"})
                row = row.model_copy(update={"instrument": instrument})
            rows.append(row)
        return rows

    monkeypatch.setattr(adapter_module, "parse_universe", shifted)
    adapter, _info = _adapter()
    session = _session()
    positions = await adapter.get_positions(session)
    assert positions[0].instrument.canonical_symbol == "ETH-PERP"
    assert positions[0].instrument.venue_symbol == "ETH"
    payments = await adapter.get_funding_payments(session, _SINCE)
    assert payments[0].instrument_symbol == "ETH-PERP"


async def test_writes_and_the_private_stream_are_not_supported() -> None:
    adapter, info = _adapter()
    session = _session()
    instrument = (await adapter.list_instruments(session))[0]
    with pytest.raises(NotSupported):
        await adapter.validate_credentials(session)
    with pytest.raises(NotSupported):
        await adapter.place_order(session, None)  # type: ignore[arg-type]
    with pytest.raises(NotSupported):
        await adapter.cancel_order(session, instrument, "nope")
    with pytest.raises(NotSupported):
        await adapter.cancel_all(session, None)
    with pytest.raises(NotSupported):
        await adapter.close_position(session, instrument, None, "nope")
    with pytest.raises(NotSupported):
        await adapter.set_leverage(session, instrument, 2, MarginMode.CROSS)
    with pytest.raises(NotSupported):
        await adapter.set_tp_sl(session, instrument, None, None)
    await adapter.ping(session)
    stream = adapter.subscribe_private(session)
    with pytest.raises(NotSupported) as caught:
        await anext(stream)
    assert caught.value.operation == "subscribe_private"
    assert "11" * 20 not in caught.value.message
    await adapter.aclose()
    await adapter.aclose()
    with pytest.raises(ValidationFailed):
        await adapter.ping(session)
    assert any(name == "allMids" for name, _values in info.calls)


def test_map_error_passes_trading_errors_and_does_not_swallow_cancellation() -> None:
    adapter, _info = _adapter()
    original = ValidationFailed("account mode is not supported yet")
    assert adapter.map_error(original) is original
    down = adapter.map_error(RuntimeError("secret body"))
    assert isinstance(down, ExchangeDown)
    assert down.message == "hyperliquid is unavailable"
    assert "secret" not in down.message
    with pytest.raises(asyncio.CancelledError):
        adapter.map_error(asyncio.CancelledError())


async def test_recorded_fills_use_the_fixture_and_ping_is_one_info_call() -> None:
    adapter, info = _adapter()
    session = _session()
    await adapter.ping(session)
    fills = await adapter.get_fills(session, _SINCE)
    assert [fill.exchange_trade_id for fill in fills] == ["524264102083411", "618673142567580"]
    assert {fill.order_side for fill in fills} == {OrderSide.BUY, OrderSide.SELL}
    assert all(fill.client_order_id is None for fill in fills)
    assert all(fill.is_maker is False for fill in fills)
    assert sum(1 for name, _values in info.calls if name == "allMids") == 1


def test_history_limits_use_the_recorded_fallback() -> None:
    assert _USER_FILLS_BY_TIME_PAGE_SIZE == 2000
    assert _USER_FILLS_BY_TIME_MAX_ROWS == 10_000
    assert _USER_FUNDING_PAGE_SIZE == 500
    assert _USER_FUNDING_MAX_ROWS is None


def test_millis_uses_integer_arithmetic() -> None:
    moment = datetime(2024, 1, 2, 3, 4, 5, 123000, tzinfo=UTC)
    assert _millis(moment) == 1_704_164_645_123


async def test_a_non_digit_order_id_is_rejected_before_any_request() -> None:
    adapter, client = _adapter()
    session = _session()
    instrument = (await adapter.list_instruments(session))[0]
    before = len(client.calls)
    with pytest.raises(ValidationFailed) as caught:
        await adapter.get_order_by_venue_id(session, instrument, "0xabc")
    assert caught.value.message == "hyperliquid order id is not a venue order id"
    assert "0x" not in caught.value.message
    assert "abc" not in caught.value.message
    assert client.calls[before:] == []


async def test_unified_account_mode_is_cached_for_sixty_seconds() -> None:
    class Clock:
        def __init__(self) -> None:
            self.now = datetime(2026, 12, 17, tzinfo=UTC)

        def __call__(self) -> datetime:
            return self.now

    clock = Clock()
    info = FixtureInfo()
    adapter = HyperliquidAdapter(HyperliquidNetwork.TESTNET, _ADDRESS, info, clock)
    session = _session()
    await adapter.get_balances(session)
    await adapter.get_positions(session)
    assert sum(1 for name, _values in info.calls if name == "userAbstraction") == 1
    clock.now += timedelta(seconds=60)
    await adapter.get_positions(session)
    assert sum(1 for name, _values in info.calls if name == "userAbstraction") == 2


async def test_a_non_unified_account_mode_is_not_cached() -> None:
    class Clock:
        def __init__(self) -> None:
            self.now = datetime(2026, 12, 17, tzinfo=UTC)

        def __call__(self) -> datetime:
            return self.now

    clock = Clock()
    info = FixtureInfo()
    info.abstraction = "portfolio"
    adapter = HyperliquidAdapter(HyperliquidNetwork.TESTNET, _ADDRESS, info, clock)
    session = _session()
    with pytest.raises(ValidationFailed):
        await adapter.get_balances(session)
    clock.now += timedelta(seconds=1)
    with pytest.raises(ValidationFailed):
        await adapter.get_balances(session)
    assert sum(1 for name, _values in info.calls if name == "userAbstraction") == 2


async def test_a_trigger_order_cannot_be_read() -> None:
    info = FixtureInfo()
    orders = copy.deepcopy(info.open_orders)
    assert isinstance(orders, list)
    entry = orders[0]
    assert isinstance(entry, dict)
    entry["orderType"] = "Take Profit Market"
    entry["isTrigger"] = True
    info.open_orders = orders
    adapter, _client = _adapter(info)
    with pytest.raises(ValidationFailed) as caught:
        await adapter.get_open_orders(_session())
    assert caught.value.message == "hyperliquid frontendOpenOrders response could not be read"
    assert "Take Profit" not in caught.value.message
    assert "Stop" not in caught.value.message


def _funding_row(when: int, name: str) -> dict[str, object]:
    return {
        "time": when,
        "hash": name,
        "delta": {
            "type": "funding",
            "coin": "ETH",
            "usdc": "-0.000111",
            "szi": "0.0062",
            "fundingRate": "0.0000125",
            "nSamples": None,
        },
    }


async def test_fills_and_funding_are_returned_in_time_order() -> None:
    info = FixtureInfo()
    info.fill_pages = [[_fill(10, 5_000), _fill(2, 5_000), _fill(3, 4_000)]]
    info.funding_pages = [[_funding_row(2_000, "later"), _funding_row(1_000, "earlier")]]
    adapter, _client = _adapter(info)
    session = _session()
    since = datetime(1970, 1, 1, tzinfo=UTC)
    fills = await adapter.get_fills(session, since)
    assert [fill.exchange_trade_id for fill in fills] == ["3", "2", "10"]
    payments = await adapter.get_funding_payments(session, since)
    assert [payment.timestamp for payment in payments] == [
        datetime.fromtimestamp(1, UTC),
        datetime.fromtimestamp(2, UTC),
    ]
