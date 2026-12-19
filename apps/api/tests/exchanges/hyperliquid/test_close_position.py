"""Offline Hyperliquid close_position. SimVenue only. No network."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from eth_account import Account
from pydantic import SecretStr
from tests.exchanges.hyperliquid.fixture_info import load_json
from tests.exchanges.hyperliquid.sim_venue import SimVenue

from pluri_api.domain.enums import (
    ExchangeEnvironment,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionSide,
    TimeInForce,
)
from pluri_api.domain.errors import ExchangeDown, UnknownOutcome, ValidationFailed
from pluri_api.domain.models import Instrument, OrderIntent
from pluri_api.exchanges.hyperliquid.adapter import AGENT_SECRET_NAME, HyperliquidAdapter
from pluri_api.exchanges.hyperliquid.info_client import HyperliquidNetwork, info_weight
from pluri_api.exchanges.hyperliquid.instruments import parse_universe, slippage_limit_price
from pluri_api.exchanges.hyperliquid.ledger import LedgerState
from pluri_api.exchanges.hyperliquid.nonce import NonceManager
from pluri_api.exchanges.session import AdapterSession

_MASTER = "0x" + "11" * 20
_KEY = "0x" + ("cd" * 32)
_AGENT = Account.from_key(_KEY).address
_NOW = 1_700_000_000_000
_BTC_MID = Decimal("46027.5")
_BTC_SZ = 5
_OPEN_ID = "11" * 16
_CLOSE_ID = "22" * 16
_BOUND = "hyperliquid adapter is bound to a different account"


class _MsClock:
    def __init__(self, now: int = _NOW) -> None:
        self.now = now

    def __call__(self) -> int:
        return self.now


class _Guard:
    async def ensure_within_limit(self) -> None:
        return None


def _utc() -> datetime:
    return datetime(2026, 12, 19, tzinfo=UTC)


def _btc() -> Instrument:
    raw = load_json("testnet/meta.json")
    assert isinstance(raw, dict)
    for item in parse_universe(raw):
        if item.instrument.venue_symbol == "BTC":
            return item.instrument
    raise AssertionError("BTC is missing from the recorded universe")


def _session(
    *,
    account_ref: str = "acct-1",
    secret: str | None = _KEY,
    environment: ExchangeEnvironment = ExchangeEnvironment.TESTNET,
) -> AdapterSession:
    secrets = {} if secret is None else {AGENT_SECRET_NAME: SecretStr(secret)}
    return AdapterSession(
        account_ref=account_ref,
        exchange_code="hyperliquid",
        environment=environment,
        secrets=secrets,
    )


def _trading() -> tuple[HyperliquidAdapter, SimVenue, _MsClock]:
    clock = _MsClock()
    venue = SimVenue(clock, agent_address=_AGENT)
    venue.set_mid("BTC", _BTC_MID)
    adapter = HyperliquidAdapter(
        HyperliquidNetwork.TESTNET,
        _MASTER,
        venue,
        _utc,
        exchange_client=venue,
        nonce_manager=NonceManager(clock),
        skew_guard=_Guard(),
        ms_clock=clock,
    )
    return adapter, venue, clock


def _hidden(text: str) -> None:
    assert _KEY not in text
    assert _KEY[2:] not in text
    assert _MASTER not in text
    assert _MASTER[2:] not in text
    assert _AGENT not in text
    assert _AGENT[2:] not in text


def _market(client_id: str, side: OrderSide, quantity: str) -> OrderIntent:
    return OrderIntent.model_validate(
        {
            "client_order_id": client_id,
            "instrument": _btc(),
            "order_side": side,
            "order_type": OrderType.MARKET,
            "quantity": Decimal(quantity),
            "limit_price": None,
            "time_in_force": TimeInForce.IOC,
            "reduce_only": False,
            "max_slippage_bps": 100,
        }
    )


async def _open_long(
    adapter: HyperliquidAdapter,
    quantity: str = "0.001",
) -> None:
    await adapter.place_order(_session(), _market(_OPEN_ID, OrderSide.BUY, quantity))


async def _open_short(
    adapter: HyperliquidAdapter,
    quantity: str = "0.001",
) -> None:
    await adapter.place_order(_session(), _market(_OPEN_ID, OrderSide.SELL, quantity))


def _wire(venue: SimVenue) -> dict[str, object]:
    action = venue.received_actions[-1]
    assert isinstance(action, dict)
    orders = action["orders"]
    assert isinstance(orders, list)
    wire = orders[0]
    assert isinstance(wire, dict)
    return wire


async def test_full_close_of_a_long() -> None:
    adapter, venue, _clock = _trading()
    await _open_long(adapter)
    closed = await adapter.close_position(
        _session(),
        _btc(),
        None,
        _CLOSE_ID,
        max_slippage_bps=100,
    )
    assert closed.status is OrderStatus.FILLED
    assert closed.reduce_only is True
    assert closed.order_side is OrderSide.SELL
    assert closed.order_type is OrderType.MARKET
    assert await adapter.get_positions(_session()) == []
    assert venue.action_calls == 2


async def test_full_close_of_a_short() -> None:
    adapter, venue, _clock = _trading()
    await _open_short(adapter)
    closed = await adapter.close_position(
        _session(),
        _btc(),
        None,
        _CLOSE_ID,
        max_slippage_bps=100,
    )
    assert closed.status is OrderStatus.FILLED
    assert closed.order_side is OrderSide.BUY
    assert await adapter.get_positions(_session()) == []
    assert venue.action_calls == 2


async def test_partial_close_leaves_the_remainder() -> None:
    adapter, _venue, _clock = _trading()
    await _open_long(adapter, "0.002")
    closed = await adapter.close_position(
        _session(),
        _btc(),
        Decimal("0.001"),
        _CLOSE_ID,
        max_slippage_bps=100,
    )
    assert closed.status is OrderStatus.FILLED
    left = await adapter.get_positions(_session())
    assert len(left) == 1
    assert left[0].side is PositionSide.LONG
    assert left[0].size == Decimal("0.001")


async def test_quantity_above_the_open_size_sends_nothing() -> None:
    adapter, venue, _clock = _trading()
    await _open_long(adapter)
    before = venue.action_calls
    with pytest.raises(ValidationFailed, match="larger than the open position"):
        await adapter.close_position(
            _session(),
            _btc(),
            Decimal("0.002"),
            _CLOSE_ID,
            max_slippage_bps=100,
        )
    assert venue.action_calls == before
    left = await adapter.get_positions(_session())
    assert left[0].size == Decimal("0.001")


@pytest.mark.parametrize("quantity", [Decimal("0"), Decimal("-0.001"), Decimal("0.001001")])
async def test_bad_quantities_send_nothing(quantity: Decimal) -> None:
    adapter, venue, _clock = _trading()
    await _open_long(adapter)
    before = venue.action_calls
    with pytest.raises(ValidationFailed):
        await adapter.close_position(
            _session(),
            _btc(),
            quantity,
            _CLOSE_ID,
            max_slippage_bps=100,
        )
    assert venue.action_calls == before


async def test_position_side_mismatch_sends_nothing() -> None:
    adapter, venue, _clock = _trading()
    await _open_long(adapter)
    before = venue.action_calls
    with pytest.raises(ValidationFailed, match="position_side"):
        await adapter.close_position(
            _session(),
            _btc(),
            None,
            _CLOSE_ID,
            PositionSide.SHORT,
            max_slippage_bps=100,
        )
    assert venue.action_calls == before


async def test_no_open_position_sends_nothing() -> None:
    adapter, venue, _clock = _trading()
    with pytest.raises(ValidationFailed, match="no open position to close"):
        await adapter.close_position(
            _session(),
            _btc(),
            None,
            _CLOSE_ID,
            max_slippage_bps=100,
        )
    assert venue.action_calls == 0


@pytest.mark.parametrize("bps", [None, 0, 1001, True, 1.5])
async def test_bad_slippage_sends_nothing(bps: object) -> None:
    adapter, venue, _clock = _trading()
    await _open_long(adapter)
    before = venue.action_calls
    with pytest.raises(ValidationFailed):
        await adapter.close_position(
            _session(),
            _btc(),
            None,
            _CLOSE_ID,
            max_slippage_bps=bps,  # type: ignore[arg-type]
        )
    assert venue.action_calls == before


async def test_positions_read_failure_sends_nothing() -> None:
    adapter, venue, _clock = _trading()
    await _open_long(adapter)
    before = venue.action_calls
    venue.info_fail("clearinghouseState", after=0)
    with pytest.raises(ExchangeDown):
        await adapter.close_position(
            _session(),
            _btc(),
            None,
            _CLOSE_ID,
            max_slippage_bps=100,
        )
    assert venue.action_calls == before


async def test_unclear_close_then_retry_after_conclusive_time() -> None:
    adapter, venue, clock = _trading()
    await _open_long(adapter)
    before = venue.action_calls
    venue.arm("drop_reply")
    with pytest.raises(UnknownOutcome) as caught:
        await adapter.close_position(
            _session(),
            _btc(),
            None,
            _CLOSE_ID,
            max_slippage_bps=100,
        )
    assert caught.value.conclusive_after_ms == clock.now + 8000 + 10000
    assert venue.action_calls == before + 1
    clock.now = caught.value.conclusive_after_ms
    found = await adapter.close_position(
        _session(),
        _btc(),
        None,
        _CLOSE_ID,
        max_slippage_bps=100,
    )
    assert found.client_order_id == _CLOSE_ID
    assert found.status is OrderStatus.FILLED
    assert venue.action_calls == before + 1
    entry = adapter._ledger.get("acct-1", _CLOSE_ID)
    assert entry is not None
    assert entry.state is LedgerState.PLACED


async def test_closing_action_is_reduce_only_and_capped_from_the_mid() -> None:
    adapter, venue, _clock = _trading()
    await _open_long(adapter)
    await adapter.close_position(
        _session(),
        _btc(),
        None,
        _CLOSE_ID,
        max_slippage_bps=100,
    )
    sell = _wire(venue)
    assert sell["r"] is True
    sell_limit = sell["t"]
    assert isinstance(sell_limit, dict)
    assert sell_limit["limit"] == {"tif": "Ioc"}
    sell_price = Decimal(str(sell["p"]))
    assert sell_price < _BTC_MID
    assert sell_price == slippage_limit_price(_BTC_MID, 100, False, _BTC_SZ)

    adapter, venue, _clock = _trading()
    await _open_short(adapter)
    await adapter.close_position(
        _session(),
        _btc(),
        None,
        _CLOSE_ID,
        max_slippage_bps=100,
    )
    buy = _wire(venue)
    assert buy["r"] is True
    buy_price = Decimal(str(buy["p"]))
    assert buy_price > _BTC_MID
    assert buy_price == slippage_limit_price(_BTC_MID, 100, True, _BTC_SZ)


async def test_ioc_partial_fill_leaves_the_remaining_position() -> None:
    adapter, venue, _clock = _trading()
    await _open_long(adapter, "0.002")
    venue.arm("partial_fill_reply", fraction=Decimal("0.5"))
    closed = await adapter.close_position(
        _session(),
        _btc(),
        None,
        _CLOSE_ID,
        max_slippage_bps=100,
    )
    assert closed.status is OrderStatus.CANCELLED
    assert closed.raw_status == "filled_partial"
    assert closed.filled_quantity == Decimal("0.001")
    left = await adapter.get_positions(_session())
    assert len(left) == 1
    assert left[0].size == Decimal("0.001")


async def test_account_binding_and_missing_secret_are_refused() -> None:
    adapter, venue, _clock = _trading()
    await _open_long(adapter)
    before = venue.action_calls
    with pytest.raises(ValidationFailed) as bound:
        await adapter.close_position(
            _session(account_ref="acct-2"),
            _btc(),
            None,
            _CLOSE_ID,
            max_slippage_bps=100,
        )
    assert bound.value.message == _BOUND
    _hidden(f"{bound.value!s} {bound.value!r} {bound.value.message}")
    with pytest.raises(ValidationFailed) as missing:
        await adapter.close_position(
            _session(secret=None),
            _btc(),
            None,
            _CLOSE_ID,
            max_slippage_bps=100,
        )
    _hidden(f"{missing.value!s} {missing.value!r} {missing.value.message}")
    assert venue.action_calls == before


async def test_live_session_is_refused() -> None:
    adapter, venue, _clock = _trading()
    await _open_long(adapter)
    before = venue.action_calls
    with pytest.raises(ValidationFailed):
        await adapter.close_position(
            _session(environment=ExchangeEnvironment.LIVE),
            _btc(),
            None,
            _CLOSE_ID,
            max_slippage_bps=100,
        )
    assert venue.action_calls == before


def test_close_position_weight_is_place_order_plus_positions_read() -> None:
    adapter, _venue, _clock = _trading()
    expected = (
        adapter.rate_limits.default_request_weights["place_order"]
        + info_weight("userAbstraction")
        + info_weight("clearinghouseState")
    )
    assert adapter.rate_limits.default_request_weights["close_position"] == expected
    assert adapter.capabilities.supports_close_position is True
    assert adapter.capabilities.can_close_positions is True


async def test_repeat_close_id_reads_no_positions_and_sends_nothing() -> None:
    adapter, venue, _clock = _trading()
    await _open_long(adapter)
    first = await adapter.close_position(
        _session(),
        _btc(),
        None,
        _CLOSE_ID,
        max_slippage_bps=100,
    )
    info_before = list(venue.info_calls)
    sends_before = venue.action_calls
    again = await adapter.close_position(
        _session(),
        _btc(),
        None,
        _CLOSE_ID,
        max_slippage_bps=100,
    )
    assert again == first
    assert venue.action_calls == sends_before
    assert venue.info_calls == info_before


async def test_repeat_close_id_with_different_slippage_is_refused() -> None:
    adapter, venue, _clock = _trading()
    await _open_long(adapter)
    await adapter.close_position(
        _session(),
        _btc(),
        None,
        _CLOSE_ID,
        max_slippage_bps=100,
    )
    before = venue.action_calls
    with pytest.raises(ValidationFailed, match="different parameters"):
        await adapter.close_position(
            _session(),
            _btc(),
            None,
            _CLOSE_ID,
            max_slippage_bps=50,
        )
    assert venue.action_calls == before


def _venue_state(venue: SimVenue) -> tuple[dict[str, Decimal], tuple[object, ...]]:
    return dict(venue._positions), tuple(venue.fills)


async def test_unclear_close_retry_before_conclusive_time_sends_nothing() -> None:
    adapter, venue, clock = _trading()
    await _open_long(adapter)
    before = venue.action_calls
    venue.arm("drop_reply")
    with pytest.raises(UnknownOutcome) as first:
        await adapter.close_position(
            _session(),
            _btc(),
            None,
            _CLOSE_ID,
            max_slippage_bps=100,
        )
    conclusive = first.value.conclusive_after_ms
    assert conclusive is not None
    assert venue.action_calls == before + 1
    state_after_drop = _venue_state(venue)
    clock.now = conclusive - 1
    with pytest.raises(UnknownOutcome) as early:
        await adapter.close_position(
            _session(),
            _btc(),
            None,
            _CLOSE_ID,
            max_slippage_bps=100,
        )
    assert early.value.conclusive_after_ms == conclusive
    assert venue.action_calls == before + 1
    assert _venue_state(venue) == state_after_drop
    clock.now = conclusive
    found = await adapter.close_position(
        _session(),
        _btc(),
        None,
        _CLOSE_ID,
        max_slippage_bps=100,
    )
    assert found.client_order_id == _CLOSE_ID
    assert found.status is OrderStatus.FILLED
    assert venue.action_calls == before + 1


async def test_close_with_an_opening_client_id_is_refused() -> None:
    adapter, venue, _clock = _trading()
    await _open_long(adapter)
    before = venue.action_calls
    with pytest.raises(ValidationFailed, match="different parameters") as caught:
        await adapter.close_position(
            _session(),
            _btc(),
            None,
            _OPEN_ID,
            max_slippage_bps=100,
        )
    _hidden(f"{caught.value!s} {caught.value!r} {caught.value.message}")
    assert venue.action_calls == before
    left = await adapter.get_positions(_session())
    assert len(left) == 1
    assert left[0].side is PositionSide.LONG
    assert left[0].size == Decimal("0.001")


async def test_matching_position_side_closes_and_changed_quantity_is_refused() -> None:
    adapter, venue, _clock = _trading()
    await _open_long(adapter)
    before = venue.action_calls
    closed = await adapter.close_position(
        _session(),
        _btc(),
        None,
        _CLOSE_ID,
        PositionSide.LONG,
        max_slippage_bps=100,
    )
    assert closed.status is OrderStatus.FILLED
    assert venue.action_calls == before + 1
    assert await adapter.get_positions(_session()) == []

    adapter, venue, _clock = _trading()
    await _open_short(adapter)
    before = venue.action_calls
    closed = await adapter.close_position(
        _session(),
        _btc(),
        None,
        _CLOSE_ID,
        PositionSide.SHORT,
        max_slippage_bps=100,
    )
    assert closed.status is OrderStatus.FILLED
    assert venue.action_calls == before + 1
    assert await adapter.get_positions(_session()) == []

    adapter, venue, _clock = _trading()
    await _open_long(adapter, "0.002")
    await adapter.close_position(
        _session(),
        _btc(),
        None,
        _CLOSE_ID,
        max_slippage_bps=100,
    )
    before = venue.action_calls
    with pytest.raises(ValidationFailed, match="different parameters"):
        await adapter.close_position(
            _session(),
            _btc(),
            Decimal("0.001"),
            _CLOSE_ID,
            max_slippage_bps=100,
        )
    assert venue.action_calls == before

    adapter, venue, _clock = _trading()
    await _open_long(adapter, "0.002")
    await adapter.close_position(
        _session(),
        _btc(),
        Decimal("0.001"),
        _CLOSE_ID,
        max_slippage_bps=100,
    )
    before = venue.action_calls
    with pytest.raises(ValidationFailed, match="different parameters"):
        await adapter.close_position(
            _session(),
            _btc(),
            Decimal("0.002"),
            _CLOSE_ID,
            max_slippage_bps=100,
        )
    assert venue.action_calls == before
