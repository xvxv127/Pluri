"""Offline Hyperliquid market orders. Fake clients and a fake clock. No network."""

from __future__ import annotations

import copy
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from eth_account import Account
from pydantic import SecretStr
from tests.exchanges.hyperliquid.fixture_info import FixtureInfo, load_json

from pluri_api.domain.enums import (
    ExchangeEnvironment,
    OrderSide,
    OrderStatus,
    OrderType,
    TimeInForce,
)
from pluri_api.domain.errors import ExchangeDown, ExchangeRejected, UnknownOutcome, ValidationFailed
from pluri_api.domain.models import Instrument, OrderIntent
from pluri_api.exchanges.hyperliquid.adapter import AGENT_SECRET_NAME, HyperliquidAdapter
from pluri_api.exchanges.hyperliquid.info_client import HyperliquidNetwork, info_weight
from pluri_api.exchanges.hyperliquid.instruments import parse_universe, slippage_limit_price
from pluri_api.exchanges.hyperliquid.ledger import LedgerState
from pluri_api.exchanges.hyperliquid.nonce import NonceManager
from pluri_api.exchanges.session import AdapterSession

_MASTER = "0x" + "11" * 20
_KEY = "0x" + ("cd" * 32)
_CLIENT_ID = "69582900fc6a094d9552f0a70876c722"
_NOW = 1_700_000_000_000
_RESTING = load_json("exchange_replies/A_place.json")
_BTC_MID = Decimal("46027.5")
_BTC_SZ = 5


class _MsClock:
    def __init__(self, now: int = _NOW) -> None:
        self.now = now

    def __call__(self) -> int:
        return self.now


class _Guard:
    async def ensure_within_limit(self) -> None:
        return None


class _Exchange:
    def __init__(self) -> None:
        self.calls: list[tuple[object, int, object, int | None]] = []
        self.reply: object = _filled_reply()
        self.error: Exception | None = None

    async def post_action(
        self,
        action: object,
        nonce: int,
        signature: object,
        expires_after: int | None = None,
    ) -> dict[str, object]:
        self.calls.append((action, nonce, signature, expires_after))
        if self.error is not None:
            raise self.error
        if not isinstance(self.reply, dict):
            raise RuntimeError("stand-in reply is not an object")
        return _echo_cloid(self.reply, action)


def _utc() -> datetime:
    return datetime(2026, 12, 18, tzinfo=UTC)


def _btc() -> Instrument:
    raw = load_json("testnet/meta.json")
    assert isinstance(raw, dict)
    for item in parse_universe(raw):
        if item.instrument.venue_symbol == "BTC":
            return item.instrument
    raise AssertionError("BTC is missing from the recorded universe")


def _intent(**overrides: object) -> OrderIntent:
    payload: dict[str, object] = {
        "client_order_id": _CLIENT_ID,
        "instrument": _btc(),
        "order_side": OrderSide.BUY,
        "order_type": OrderType.MARKET,
        "quantity": Decimal("0.001"),
        "limit_price": None,
        "time_in_force": TimeInForce.IOC,
        "reduce_only": False,
        "max_slippage_bps": 100,
    }
    payload.update(overrides)
    return OrderIntent.model_validate(payload)


def _session(*, secret: str | None = _KEY) -> AdapterSession:
    secrets = {} if secret is None else {AGENT_SECRET_NAME: SecretStr(secret)}
    return AdapterSession(
        account_ref="acct-1",
        exchange_code="hyperliquid",
        environment=ExchangeEnvironment.TESTNET,
        secrets=secrets,
    )


def _trading(
    info: FixtureInfo | None = None,
    exchange: _Exchange | None = None,
) -> tuple[HyperliquidAdapter, FixtureInfo, _Exchange]:
    client = info or FixtureInfo()
    venue = exchange or _Exchange()
    ms = _MsClock()
    adapter = HyperliquidAdapter(
        HyperliquidNetwork.TESTNET,
        _MASTER,
        client,
        _utc,
        exchange_client=venue,
        nonce_manager=NonceManager(ms),
        skew_guard=_Guard(),
        ms_clock=ms,
    )
    return adapter, client, venue


def _filled_reply(total_sz: str = "0.001") -> dict[str, object]:
    return {
        "status": "ok",
        "response": {
            "type": "order",
            "data": {
                "statuses": [
                    {
                        "filled": {
                            "oid": 11,
                            "totalSz": total_sz,
                            "avgPx": "46000",
                            "cloid": "0x" + _CLIENT_ID,
                        }
                    }
                ]
            },
        },
    }


def _echo_cloid(reply: dict[str, object], action: object) -> dict[str, object]:
    copied = copy.deepcopy(reply)
    if not isinstance(action, dict):
        return copied
    orders = action.get("orders")
    if not isinstance(orders, list) or not orders or not isinstance(orders[0], dict):
        return copied
    cloid = orders[0].get("c")
    response = copied.get("response")
    if not isinstance(cloid, str) or not isinstance(response, dict):
        return copied
    data = response.get("data")
    if not isinstance(data, dict):
        return copied
    statuses = data.get("statuses")
    if not isinstance(statuses, list) or not statuses or not isinstance(statuses[0], dict):
        return copied
    body = statuses[0].get("resting") or statuses[0].get("filled")
    if isinstance(body, dict):
        body["cloid"] = cloid
    return copied


def _assert_no_key(value: object) -> None:
    text = f"{value!s}{value!r}"
    if hasattr(value, "model_dump"):
        text += str(value.model_dump())
    if hasattr(value, "message"):
        text += str(value.message)
    assert _KEY not in text
    assert ("cd" * 32) not in text


def _wire(venue: _Exchange) -> dict[str, object]:
    action = venue.calls[0][0]
    assert isinstance(action, dict)
    orders = action["orders"]
    assert isinstance(orders, list)
    wire = orders[0]
    assert isinstance(wire, dict)
    return wire


async def test_market_buy_sends_ioc_at_the_derived_cap() -> None:
    adapter, info, venue = _trading()
    order = await adapter.place_order(_session(), _intent())
    expected = slippage_limit_price(_BTC_MID, 100, True, _BTC_SZ)
    assert expected == Decimal("46487")
    wire = _wire(venue)
    assert wire["p"] == "46487"
    limit = wire["t"]
    assert isinstance(limit, dict)
    assert limit["limit"] == {"tif": "Ioc"}
    assert order.order_type is OrderType.MARKET
    assert order.limit_price is None
    assert order.status is OrderStatus.FILLED
    assert order.time_in_force is TimeInForce.IOC
    assert any(name == "allMids" for name, _params in info.calls)
    assert len(venue.calls) == 1
    _assert_no_key(order)


async def test_market_sell_uses_the_upward_cap() -> None:
    adapter, _info, venue = _trading()
    await adapter.place_order(_session(), _intent(order_side=OrderSide.SELL))
    expected = slippage_limit_price(_BTC_MID, 100, False, _BTC_SZ)
    assert expected == Decimal("45568")
    assert _wire(venue)["p"] == "45568"


async def test_reduce_only_market_passes_through() -> None:
    adapter, _info, venue = _trading()
    order = await adapter.place_order(_session(), _intent(reduce_only=True))
    assert order.reduce_only is True
    assert _wire(venue)["r"] is True


@pytest.mark.parametrize("bps", [None, 0, -1])
async def test_bad_slippage_sends_nothing(bps: object) -> None:
    adapter, _info, venue = _trading()
    if bps is None:
        intent = _intent(max_slippage_bps=None)
    else:
        intent = OrderIntent.model_construct(
            client_order_id=_CLIENT_ID,
            instrument=_btc(),
            order_side=OrderSide.BUY,
            order_type=OrderType.MARKET,
            quantity=Decimal("0.001"),
            limit_price=None,
            time_in_force=TimeInForce.IOC,
            reduce_only=False,
            leverage=None,
            take_profit=None,
            stop_loss=None,
            max_slippage_bps=bps,
        )
    with pytest.raises(ValidationFailed):
        await adapter.place_order(_session(), intent)
    assert venue.calls == []
    assert adapter._ledger.get("acct-1", _CLIENT_ID) is None


def _constructed_market(*, bps: int, client_order_id: str = _CLIENT_ID) -> OrderIntent:
    return OrderIntent.model_construct(
        client_order_id=client_order_id,
        instrument=_btc(),
        order_side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        quantity=Decimal("0.001"),
        limit_price=None,
        time_in_force=TimeInForce.IOC,
        reduce_only=False,
        leverage=None,
        take_profit=None,
        stop_loss=None,
        max_slippage_bps=bps,
    )


@pytest.mark.parametrize("bps", [1001, 5000])
async def test_slippage_above_1000_fails_before_any_network(bps: int) -> None:
    adapter, info, venue = _trading()
    with pytest.raises(ValidationFailed, match="1 to 1000"):
        await adapter.place_order(_session(), _constructed_market(bps=bps))
    assert info.calls == []
    assert venue.calls == []
    assert adapter._ledger.get("acct-1", _CLIENT_ID) is None


@pytest.mark.parametrize("bps", [1, 1000])
async def test_slippage_bounds_1_and_1000_are_accepted(bps: int) -> None:
    adapter, _info, venue = _trading()
    order = await adapter.place_order(_session(), _intent(max_slippage_bps=bps))
    assert order.status is OrderStatus.FILLED
    assert len(venue.calls) == 1


async def test_each_new_market_id_reads_a_fresh_mid() -> None:
    adapter, info, venue = _trading()
    assert isinstance(info.mids, dict)
    first = await adapter.place_order(_session(), _intent())
    first_price = _wire(venue)["p"]
    info.mids = {**info.mids, "BTC": "50000"}
    second = await adapter.place_order(
        _session(),
        _intent(client_order_id="11" * 16),
    )
    second_action = venue.calls[1][0]
    assert isinstance(second_action, dict)
    second_orders = second_action["orders"]
    assert isinstance(second_orders, list)
    second_wire = second_orders[0]
    assert isinstance(second_wire, dict)
    assert first.client_order_id != second.client_order_id
    assert first_price != second_wire["p"]
    assert sum(1 for name, _params in info.calls if name == "allMids") == 2


async def test_market_gtc_is_refused() -> None:
    adapter, _info, venue = _trading()
    with pytest.raises(ValidationFailed, match="IOC"):
        await adapter.place_order(_session(), _intent(time_in_force=TimeInForce.GTC))
    assert venue.calls == []


@pytest.mark.parametrize(
    "mutate",
    ["missing", "zero", "negative", "fetch"],
)
async def test_bad_mid_sends_nothing_and_leaves_no_ledger(mutate: str) -> None:
    adapter, info, venue = _trading()
    assert isinstance(info.mids, dict)
    if mutate == "missing":
        info.mids = {key: value for key, value in info.mids.items() if key != "BTC"}
    elif mutate == "zero":
        info.mids = {**info.mids, "BTC": "0"}
    elif mutate == "negative":
        info.mids = {**info.mids, "BTC": "-1"}
    else:
        info.fail_after["allMids"] = 0
        info.fail_error = ExchangeDown("hyperliquid is unavailable")
    expected = ExchangeDown if mutate == "fetch" else ValidationFailed
    with pytest.raises(expected):
        await adapter.place_order(_session(), _intent())
    assert venue.calls == []
    assert adapter._ledger.get("acct-1", _CLIENT_ID) is None


async def test_repeat_market_id_makes_no_info_call() -> None:
    adapter, info, venue = _trading()
    first = await adapter.place_order(_session(), _intent())
    info_before = len(info.calls)
    sends_before = len(venue.calls)
    again = await adapter.place_order(_session(), _intent())
    assert again == first
    assert len(info.calls) == info_before
    assert len(venue.calls) == sends_before
    assert all(name != "allMids" for name, _params in info.calls[info_before:])
    assert all(name != "meta" for name, _params in info.calls[info_before:])


async def test_same_id_with_different_bps_is_refused() -> None:
    adapter, _info, venue = _trading()
    await adapter.place_order(_session(), _intent())
    with pytest.raises(ValidationFailed, match="different parameters"):
        await adapter.place_order(_session(), _intent(max_slippage_bps=50))
    assert len(venue.calls) == 1


async def test_ioc_partial_fill_is_cancelled() -> None:
    adapter, _info, venue = _trading()
    venue.reply = _filled_reply("0.0004")
    order = await adapter.place_order(_session(), _intent())
    assert order.status is OrderStatus.CANCELLED
    assert order.quantity == Decimal("0.001")
    assert order.filled_quantity == Decimal("0.0004")
    assert order.raw_status == "filled_partial"
    assert order.order_type is OrderType.MARKET
    assert order.limit_price is None


async def test_ioc_limit_partial_fill_is_cancelled() -> None:
    adapter, _info, venue = _trading()
    venue.reply = _filled_reply("0.0004")
    order = await adapter.place_order(
        _session(),
        _intent(
            order_type=OrderType.LIMIT,
            limit_price=Decimal("30000"),
            time_in_force=TimeInForce.IOC,
            max_slippage_bps=None,
        ),
    )
    assert order.status is OrderStatus.CANCELLED
    assert order.raw_status == "filled_partial"


@pytest.mark.parametrize("total_sz", ["0.002", "0"])
async def test_ioc_impossible_filled_size_is_unresolved(total_sz: str) -> None:
    adapter, _info, venue = _trading()
    venue.reply = _filled_reply(total_sz)
    with pytest.raises(UnknownOutcome):
        await adapter.place_order(_session(), _intent())
    entry = adapter._ledger.get("acct-1", _CLIENT_ID)
    assert entry is not None
    assert entry.state is LedgerState.UNRESOLVED
    assert len(venue.calls) == 1


async def test_resting_reply_for_ioc_is_unresolved() -> None:
    adapter, _info, venue = _trading()
    venue.reply = _RESTING
    with pytest.raises(UnknownOutcome):
        await adapter.place_order(_session(), _intent())
    entry = adapter._ledger.get("acct-1", _CLIENT_ID)
    assert entry is not None
    assert entry.state is LedgerState.UNRESOLVED
    assert len(venue.calls) == 1


async def test_gtc_partial_fill_stays_unknown() -> None:
    adapter, _info, venue = _trading()
    venue.reply = _filled_reply("0.0004")
    order = await adapter.place_order(
        _session(),
        _intent(
            order_type=OrderType.LIMIT,
            limit_price=Decimal("30000"),
            time_in_force=TimeInForce.GTC,
            max_slippage_bps=None,
        ),
    )
    assert order.status is OrderStatus.UNKNOWN
    assert order.raw_status == "filled_partial"


async def test_market_reject_is_exchange_rejected() -> None:
    adapter, _info, venue = _trading()
    venue.reply = load_json("exchange_replies/B_place.json")
    with pytest.raises(ExchangeRejected):
        await adapter.place_order(_session(), _intent())
    entry = adapter._ledger.get("acct-1", _CLIENT_ID)
    assert entry is not None
    assert entry.state is LedgerState.REJECTED


def test_place_order_weight_includes_all_mids() -> None:
    adapter, *_rest = _trading()
    without_leverage = (
        1 + info_weight("meta") + info_weight("userAbstraction") + info_weight("allMids")
    )
    expected = without_leverage + info_weight("activeAssetData")
    assert without_leverage == 43
    assert expected == 63
    assert adapter.rate_limits.default_request_weights["place_order"] == expected
    assert adapter.capabilities.market_order_style.value == "IOC_LIMIT_WITH_SLIPPAGE"
    assert Account.from_key(_KEY).address
