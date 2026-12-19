"""End-to-end Hyperliquid scenarios against SimVenue. Simulated replies only."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from eth_account import Account
from pydantic import SecretStr
from tests.exchanges.hyperliquid.fixture_info import load_json
from tests.exchanges.hyperliquid.sim_venue import SIMULATED, SimVenue

from pluri_api.domain.enums import (
    ExchangeEnvironment,
    OrderSide,
    OrderStatus,
    OrderType,
    TimeInForce,
)
from pluri_api.domain.errors import (
    ExchangeDown,
    ExchangeRejected,
    RateLimited,
    UnknownOutcome,
    ValidationFailed,
)
from pluri_api.domain.models import Instrument, OrderIntent
from pluri_api.exchanges.hyperliquid.adapter import AGENT_SECRET_NAME, HyperliquidAdapter
from pluri_api.exchanges.hyperliquid.info_client import HyperliquidNetwork
from pluri_api.exchanges.hyperliquid.instruments import parse_universe
from pluri_api.exchanges.hyperliquid.ledger import LedgerState
from pluri_api.exchanges.hyperliquid.nonce import NonceManager
from pluri_api.exchanges.hyperliquid.signing import cancel_by_cloid_action, order_action, order_wire
from pluri_api.exchanges.session import AdapterSession

_MASTER = "0x" + "11" * 20
_KEY = "0x" + ("cd" * 32)
_AGENT = Account.from_key(_KEY).address
_CLIENT_ID = "69582900fc6a094d9552f0a70876c722"
_NOW = 1_700_000_000_000
_MID = Decimal("100")


class _MsClock:
    def __init__(self, now: int = _NOW) -> None:
        self.now = now

    def __call__(self) -> int:
        return self.now


class _Guard:
    async def ensure_within_limit(self) -> None:
        return None


def _utc_from(clock: _MsClock):
    def _utc() -> datetime:
        return datetime.fromtimestamp(clock.now / 1000, tz=UTC)

    return _utc


def _btc() -> Instrument:
    raw = load_json("testnet/meta.json")
    assert isinstance(raw, dict)
    for item in parse_universe(raw):
        if item.instrument.venue_symbol == "BTC":
            return item.instrument
    raise AssertionError("BTC is missing from the recorded universe")


def _session() -> AdapterSession:
    return AdapterSession(
        account_ref="acct-1",
        exchange_code="hyperliquid",
        environment=ExchangeEnvironment.TESTNET,
        secrets={AGENT_SECRET_NAME: SecretStr(_KEY)},
    )


def _limit(**overrides: object) -> OrderIntent:
    payload: dict[str, object] = {
        "client_order_id": _CLIENT_ID,
        "instrument": _btc(),
        "order_side": OrderSide.BUY,
        "order_type": OrderType.LIMIT,
        "quantity": Decimal("0.2"),
        "limit_price": Decimal("99.9"),
        "time_in_force": TimeInForce.GTC,
        "reduce_only": False,
    }
    payload.update(overrides)
    return OrderIntent.model_validate(payload)


def _market(**overrides: object) -> OrderIntent:
    payload: dict[str, object] = {
        "client_order_id": _CLIENT_ID,
        "instrument": _btc(),
        "order_side": OrderSide.BUY,
        "order_type": OrderType.MARKET,
        "quantity": Decimal("0.2"),
        "limit_price": None,
        "time_in_force": TimeInForce.IOC,
        "reduce_only": False,
        "max_slippage_bps": 100,
    }
    payload.update(overrides)
    return OrderIntent.model_validate(payload)


def _trading() -> tuple[HyperliquidAdapter, SimVenue, _MsClock]:
    clock = _MsClock()
    venue = SimVenue(clock, agent_address=_AGENT)
    venue.set_mid("BTC", _MID)
    adapter = HyperliquidAdapter(
        HyperliquidNetwork.TESTNET,
        _MASTER,
        venue,
        _utc_from(clock),
        exchange_client=venue,
        nonce_manager=NonceManager(clock),
        skew_guard=_Guard(),
        ms_clock=clock,
    )
    return adapter, venue, clock


def _ledger(adapter: HyperliquidAdapter, client_order_id: str = _CLIENT_ID):
    return adapter._ledger.get("acct-1", client_order_id)


def test_sim_venue_is_labelled_simulated() -> None:
    assert SIMULATED is True


async def test_ghost_order_drop_reply_then_conclusive_lookup() -> None:
    adapter, venue, clock = _trading()
    venue.arm("drop_reply")
    with pytest.raises(UnknownOutcome) as caught:
        await adapter.place_order(_session(), _limit())
    assert len(venue.live_orders()) == 1
    assert venue.action_calls == 1
    assert any(item.kind == "drop_reply" and item.processed for item in venue.faults_fired)
    conclusive = caught.value.conclusive_after_ms
    assert conclusive is not None
    clock.now = conclusive - 1
    with pytest.raises(UnknownOutcome):
        await adapter.place_order(_session(), _limit())
    assert venue.action_calls == 1
    clock.now = conclusive
    found = await adapter.place_order(_session(), _limit())
    assert found.status is OrderStatus.OPEN
    assert _ledger(adapter) is not None
    assert _ledger(adapter).state is LedgerState.PLACED
    assert len(venue.live_orders()) == 1
    assert venue.action_calls == 1


async def test_fail_connect_leaves_nothing_and_refuses_the_same_id() -> None:
    adapter, venue, _clock = _trading()
    venue.arm("fail_connect")
    with pytest.raises(ExchangeDown):
        await adapter.place_order(_session(), _limit())
    assert venue.orders == {}
    assert venue.action_calls == 1
    assert venue.processed_actions == 0
    entry = _ledger(adapter)
    assert entry is not None
    assert entry.state is LedgerState.NOT_SENT
    with pytest.raises(ValidationFailed, match="already used"):
        await adapter.place_order(_session(), _limit())
    assert venue.action_calls == 1
    placed = await adapter.place_order(_session(), _limit(client_order_id="22" * 16))
    assert placed.status is OrderStatus.OPEN
    assert len(venue.live_orders()) == 1
    assert venue.processed_actions == 1


async def test_expired_action_changes_nothing() -> None:
    adapter, venue, clock = _trading()
    venue.arm_delay()
    task = asyncio.create_task(adapter.place_order(_session(), _limit()))
    await venue.delay_started.wait()
    clock.now = clock.now + 8001
    venue.release_delays()
    with pytest.raises(ExchangeRejected, match="Action already expired"):
        await task
    assert venue.orders == {}
    assert venue.processed_actions == 0
    entry = _ledger(adapter)
    assert entry is not None
    assert entry.state is LedgerState.REJECTED


async def test_market_buy_fills_partial_and_no_match() -> None:
    adapter, venue, _clock = _trading()
    filled = await adapter.place_order(_session(), _market())
    assert filled.status is OrderStatus.FILLED
    assert len(venue.fills) == 1
    assert venue.fills[0].px == _MID
    stored = next(iter(venue.orders.values()))
    assert stored.price > _MID
    assert venue.live_orders() == []

    adapter, venue, _clock = _trading()
    venue.available_size = Decimal("0.1")
    partial = await adapter.place_order(_session(), _market(client_order_id="33" * 16))
    assert partial.status is OrderStatus.CANCELLED
    assert partial.raw_status == "filled_partial"
    assert len(venue.fills) == 1
    assert venue.fills[0].sz == Decimal("0.1")
    assert venue.fills[0].px == _MID
    assert venue.live_orders() == []

    adapter, venue, _clock = _trading()
    venue.arm_delay()
    task = asyncio.create_task(
        adapter.place_order(_session(), _market(client_order_id="44" * 16))
    )
    await venue.delay_started.wait()
    venue.set_mid("BTC", Decimal("200"))
    venue.release_delays()
    with pytest.raises(ExchangeRejected):
        await task
    assert venue.orders == {}
    assert venue.live_orders() == []


async def test_cancel_resting_drop_reply_and_unknown_cloid() -> None:
    adapter, venue, _clock = _trading()
    placed = await adapter.place_order(_session(), _limit())
    cancelled = await adapter.cancel_order(_session(), _btc(), _CLIENT_ID)
    assert cancelled.status is OrderStatus.CANCELLED
    assert venue.orders[int(placed.exchange_order_id or "0")].status == "canceled"

    adapter, venue, _clock = _trading()
    await adapter.place_order(_session(), _limit(client_order_id="55" * 16))
    venue.arm("drop_reply")
    with pytest.raises(UnknownOutcome):
        await adapter.cancel_order(_session(), _btc(), "55" * 16)
    assert venue.live_orders() == []
    again = await adapter.cancel_order(_session(), _btc(), "55" * 16)
    assert again.status is OrderStatus.CANCELLED

    adapter, venue, _clock = _trading()
    with pytest.raises(UnknownOutcome):
        await adapter.cancel_order(_session(), _btc(), "66" * 16)
    assert venue.orders == {}


async def test_cancel_refused_while_placement_is_unresolved() -> None:
    adapter, venue, _clock = _trading()
    venue.arm("drop_reply")
    with pytest.raises(UnknownOutcome):
        await adapter.place_order(_session(), _limit())
    sends = venue.action_calls
    with pytest.raises(UnknownOutcome):
        await adapter.cancel_order(_session(), _btc(), _CLIENT_ID)
    assert venue.action_calls == sends
    assert len(venue.live_orders()) == 1


async def test_rate_limit_and_slow_reply_send_once() -> None:
    adapter, venue, _clock = _trading()
    venue.arm("rate_limit")
    with pytest.raises(RateLimited):
        await adapter.place_order(_session(), _limit())
    entry = _ledger(adapter)
    assert entry is not None
    assert entry.state is LedgerState.UNRESOLVED
    assert venue.action_calls == 1
    assert venue.processed_actions == 0
    assert venue.orders == {}

    adapter, venue, _clock = _trading()
    venue.arm("slow_reply")
    with pytest.raises(UnknownOutcome):
        await adapter.place_order(_session(), _limit(client_order_id="77" * 16))
    entry = adapter._ledger.get("acct-1", "77" * 16)
    assert entry is not None
    assert entry.state is LedgerState.UNRESOLVED
    assert venue.action_calls == 1
    assert venue.processed_actions == 1
    assert len(venue.live_orders()) == 1


async def test_same_cloid_different_quantity_sends_nothing() -> None:
    adapter, venue, _clock = _trading()
    await adapter.place_order(_session(), _limit())
    with pytest.raises(ValidationFailed, match="different parameters"):
        await adapter.place_order(_session(), _limit(quantity=Decimal("0.3")))
    assert venue.action_calls == 1
    assert len(venue.orders) == 1


async def test_concurrent_same_id_creates_one_venue_order() -> None:
    adapter, venue, _clock = _trading()
    intent = _limit()
    first, second = await asyncio.gather(
        adapter.place_order(_session(), intent),
        adapter.place_order(_session(), intent),
    )
    assert first.exchange_order_id == second.exchange_order_id
    assert len(venue.orders) == 1
    assert venue.action_calls == 1


async def test_venue_does_not_deduplicate_client_ids() -> None:
    """The live venue accepts the same cloid twice. The adapter must never cause that."""
    clock = _MsClock()
    venue = SimVenue(clock, agent_address=_AGENT)
    venue.set_mid("BTC", _MID)
    wire = order_wire(3, True, Decimal("99.9"), Decimal("0.2"), False, "Gtc", "0x" + _CLIENT_ID)
    action = order_action([wire])
    first = await venue.post_action(action, clock.now, {"r": "0x1", "s": "0x1", "v": 27}, None)
    second = await venue.post_action(action, clock.now + 1, {"r": "0x1", "s": "0x1", "v": 27}, None)
    assert first["status"] == "ok"
    assert second["status"] == "ok"
    assert len(venue.orders_for_cloid("0x" + _CLIENT_ID)) == 2
    assert len(venue.orders) == 2


def _resting_action(cloid: str) -> dict[str, object]:
    wire = order_wire(3, True, Decimal("99.9"), Decimal("0.2"), False, "Gtc", cloid)
    return order_action([wire])


async def test_out_of_order_unused_nonce_is_accepted() -> None:
    clock = _MsClock()
    venue = SimVenue(clock, agent_address=_AGENT)
    venue.set_mid("BTC", _MID)
    first = await venue.post_action(
        _resting_action("0x" + "11" * 16), clock.now + 10, {"r": "0x1", "s": "0x1", "v": 27}, None
    )
    second = await venue.post_action(
        _resting_action("0x" + "22" * 16), clock.now + 5, {"r": "0x1", "s": "0x1", "v": 27}, None
    )
    assert first["status"] == "ok"
    assert second["status"] == "ok"
    assert len(venue.orders) == 2


async def test_reused_nonce_is_rejected() -> None:
    clock = _MsClock()
    venue = SimVenue(clock, agent_address=_AGENT)
    venue.set_mid("BTC", _MID)
    await venue.post_action(
        _resting_action("0x" + "11" * 16), clock.now, {"r": "0x1", "s": "0x1", "v": 27}, None
    )
    with pytest.raises(ExchangeRejected, match="Invalid nonce"):
        await venue.post_action(
            _resting_action("0x" + "22" * 16), clock.now, {"r": "0x1", "s": "0x1", "v": 27}, None
        )
    assert len(venue.orders) == 1


async def test_nonce_outside_the_time_window_is_rejected() -> None:
    clock = _MsClock()
    venue = SimVenue(clock, agent_address=_AGENT)
    venue.set_mid("BTC", _MID)
    two_days = 2 * 86_400_000
    one_day = 86_400_000
    with pytest.raises(ExchangeRejected, match="Invalid nonce"):
        await venue.post_action(
            _resting_action("0x" + "11" * 16),
            clock.now - two_days,
            {"r": "0x1", "s": "0x1", "v": 27},
            None,
        )
    with pytest.raises(ExchangeRejected, match="Invalid nonce"):
        await venue.post_action(
            _resting_action("0x" + "22" * 16),
            clock.now + one_day,
            {"r": "0x1", "s": "0x1", "v": 27},
            None,
        )
    assert venue.orders == {}


async def test_nonce_below_the_smallest_of_one_hundred_is_rejected() -> None:
    clock = _MsClock()
    venue = SimVenue(clock, agent_address=_AGENT)
    venue.set_mid("BTC", _MID)
    for index in range(100):
        cloid = f"0x{index:032x}"
        await venue.post_action(
            _resting_action(cloid), clock.now + index, {"r": "0x1", "s": "0x1", "v": 27}, None
        )
    with pytest.raises(ExchangeRejected, match="Invalid nonce"):
        await venue.post_action(
            _resting_action("0x" + "ff" * 16),
            clock.now - 1,
            {"r": "0x1", "s": "0x1", "v": 27},
            None,
        )
    assert len(venue.orders) == 100


async def test_ghost_fill_drop_reply_then_conclusive_lookup() -> None:
    adapter, venue, clock = _trading()
    venue.arm("drop_reply")
    with pytest.raises(UnknownOutcome) as caught:
        await adapter.place_order(_session(), _market())
    assert len(venue.fills) == 1
    assert venue.action_calls == 1
    conclusive = caught.value.conclusive_after_ms
    assert conclusive is not None
    clock.now = conclusive - 1
    with pytest.raises(UnknownOutcome):
        await adapter.place_order(_session(), _market())
    assert venue.action_calls == 1
    clock.now = conclusive
    found = await adapter.place_order(_session(), _market())
    assert found.status is OrderStatus.FILLED
    assert _ledger(adapter) is not None
    assert _ledger(adapter).state is LedgerState.PLACED
    assert len(venue.fills) == 1
    assert venue.action_calls == 1


async def test_bad_reply_leaves_one_order_unresolved() -> None:
    adapter, venue, _clock = _trading()
    venue.arm("bad_reply")
    with pytest.raises(UnknownOutcome):
        await adapter.place_order(_session(), _limit())
    entry = _ledger(adapter)
    assert entry is not None
    assert entry.state is LedgerState.UNRESOLVED
    assert len(venue.orders) == 1
    assert venue.action_calls == 1
    with pytest.raises(UnknownOutcome):
        await adapter.place_order(_session(), _limit())
    assert venue.action_calls == 1
    assert len(venue.orders) == 1


async def test_top_level_err_rejects_and_leaves_venue_empty() -> None:
    adapter, venue, _clock = _trading()
    venue.arm("top_level_err")
    with pytest.raises(ExchangeRejected):
        await adapter.place_order(_session(), _limit())
    entry = _ledger(adapter)
    assert entry is not None
    assert entry.state is LedgerState.REJECTED
    assert venue.orders == {}
    assert venue.processed_actions == 0


async def test_private_key_never_appears_in_venue_state() -> None:
    adapter, venue, _clock = _trading()
    await adapter.place_order(_session(), _limit())
    blob = repr(venue.orders) + repr(venue.fills) + repr(venue.faults_fired)
    assert _KEY not in blob
    assert "cd" * 32 not in blob
    cancel = cancel_by_cloid_action([{"asset_index": 3, "client_id": "0x" + _CLIENT_ID}])
    await venue.post_action(cancel, _NOW + 5, {"r": "0x1", "s": "0x1", "v": 27}, None)
    assert _KEY not in repr(venue.orders)
