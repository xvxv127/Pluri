"""Client ids on Hyperliquid lookups. Simulated venue and recorded fixtures only."""

from __future__ import annotations

import copy
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from eth_account import Account
from pydantic import SecretStr
from tests.exchanges.hyperliquid.fixture_info import FixtureInfo, load_json
from tests.exchanges.hyperliquid.sim_venue import SimVenue

from pluri_api.domain.enums import ExchangeEnvironment, OrderSide, OrderType, TimeInForce
from pluri_api.domain.models import Instrument, OrderIntent
from pluri_api.exchanges.hyperliquid.adapter import AGENT_SECRET_NAME, HyperliquidAdapter
from pluri_api.exchanges.hyperliquid.info_client import HyperliquidNetwork
from pluri_api.exchanges.hyperliquid.instruments import parse_universe
from pluri_api.exchanges.hyperliquid.nonce import NonceManager
from pluri_api.exchanges.session import AdapterSession

_MASTER = "0x" + "11" * 20
_KEY = "0x" + ("cd" * 32)
_AGENT = Account.from_key(_KEY).address
_CLIENT_ID = "69582900fc6a094d9552f0a70876c722"
_NOW = 1_700_000_000_000
_SINCE = datetime(2020, 1, 1, tzinfo=UTC)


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


def _limit() -> OrderIntent:
    return OrderIntent(
        client_order_id=_CLIENT_ID,
        instrument=_btc(),
        order_side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        quantity=Decimal("0.2"),
        limit_price=Decimal("99.9"),
        time_in_force=TimeInForce.GTC,
        reduce_only=False,
    )


def _sim() -> tuple[HyperliquidAdapter, SimVenue]:
    clock = _MsClock()
    venue = SimVenue(clock, agent_address=_AGENT)
    venue.set_mid("BTC", Decimal("100"))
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
    return adapter, venue


def _fixture_adapter(info: FixtureInfo | None = None) -> tuple[HyperliquidAdapter, FixtureInfo]:
    client = info or FixtureInfo()
    adapter = HyperliquidAdapter(
        HyperliquidNetwork.TESTNET,
        _MASTER,
        client,
        lambda: datetime.fromtimestamp(_NOW / 1000, tz=UTC),
    )
    return adapter, client


async def test_open_orders_return_the_client_id_of_an_order_placed_here() -> None:
    adapter, _venue = _sim()
    session = _session()
    placed = await adapter.place_order(session, _limit())
    assert placed.exchange_order_id is not None
    open_orders = await adapter.get_open_orders(session)
    assert len(open_orders) == 1
    assert open_orders[0].client_order_id == _CLIENT_ID
    assert open_orders[0].exchange_order_id == placed.exchange_order_id


async def test_venue_id_lookup_returns_the_client_id_of_an_order_placed_here() -> None:
    adapter, _venue = _sim()
    session = _session()
    placed = await adapter.place_order(session, _limit())
    assert placed.exchange_order_id is not None
    found = await adapter.get_order_by_venue_id(session, _btc(), placed.exchange_order_id)
    assert found is not None
    assert found.client_order_id == _CLIENT_ID
    by_client = await adapter.get_order_by_client_id(session, _btc(), _CLIENT_ID)
    assert by_client is not None
    assert by_client.client_order_id == _CLIENT_ID


async def test_malformed_or_missing_cloid_gives_no_client_id() -> None:
    info = FixtureInfo()
    recorded = copy.deepcopy(info.order_status["67322170136"])
    assert isinstance(recorded, dict)
    body = recorded["order"]
    assert isinstance(body, dict)
    row = body["order"]
    assert isinstance(row, dict)
    adapter, _info = _fixture_adapter(info)
    session = _session()
    missing = await adapter.get_order_by_venue_id(session, _btc(), "67322170136")
    assert missing is not None
    assert missing.client_order_id is None

    for bad in (
        "0x69582900FC6A094D9552F0A70876C722",
        "69582900fc6a094d9552f0a70876c722",
        "0x69582900fc6a094d9552f0a70876c72",
        "0x69582900fc6a094d9552f0a70876c722aa",
        "0xzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz",
    ):
        mutated = copy.deepcopy(recorded)
        mutated_body = mutated["order"]
        assert isinstance(mutated_body, dict)
        mutated_row = mutated_body["order"]
        assert isinstance(mutated_row, dict)
        mutated_row["cloid"] = bad
        info.order_status["67322170136"] = mutated
        found = await adapter.get_order_by_venue_id(session, _btc(), "67322170136")
        assert found is not None
        assert found.client_order_id is None


async def test_recorded_fills_without_cloid_keep_client_order_id_none() -> None:
    """Recorded userFillsByTime rows have no cloid field, so the id stays None."""
    recorded = load_json("testnet_account/userFillsByTime.json")
    assert isinstance(recorded, list)
    assert recorded
    for row in recorded:
        assert isinstance(row, dict)
        assert "cloid" not in row

    adapter, _info = _fixture_adapter()
    fills = await adapter.get_fills(_session(), _SINCE)
    assert fills
    assert all(fill.client_order_id is None for fill in fills)
    assert all(fill.exchange_order_id for fill in fills)


async def test_fill_with_a_valid_cloid_gives_the_client_id() -> None:
    info = FixtureInfo()
    recorded = copy.deepcopy(info.fills)
    assert isinstance(recorded, list)
    assert recorded
    row = recorded[0]
    assert isinstance(row, dict)
    row["cloid"] = "0x" + _CLIENT_ID
    info.fills = recorded
    adapter, _info = _fixture_adapter(info)
    fills = await adapter.get_fills(_session(), _SINCE)
    matched = [fill for fill in fills if fill.exchange_trade_id == str(row["tid"])]
    assert matched
    assert matched[0].client_order_id == _CLIENT_ID


@pytest.mark.parametrize(
    "bad",
    [
        "0x69582900FC6A094D9552F0A70876C722",
        "69582900fc6a094d9552f0a70876c722",
        "0x69582900fc6a094d9552f0a70876c72",
        "0x69582900fc6a094d9552f0a70876c722aa",
        "0xzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz",
        "",
        None,
        12,
    ],
)
async def test_malformed_fill_cloid_gives_no_client_id(bad: object) -> None:
    info = FixtureInfo()
    recorded = copy.deepcopy(info.fills)
    assert isinstance(recorded, list)
    row = recorded[0]
    assert isinstance(row, dict)
    row["cloid"] = bad
    info.fills = recorded
    adapter, _info = _fixture_adapter(info)
    fills = await adapter.get_fills(_session(), _SINCE)
    matched = [fill for fill in fills if fill.exchange_trade_id == str(row["tid"])]
    assert matched
    assert matched[0].client_order_id is None


async def test_simulated_fills_carry_the_order_cloid() -> None:
    adapter, _venue = _sim()
    session = _session()
    await adapter.place_order(
        session,
        OrderIntent(
            client_order_id=_CLIENT_ID,
            instrument=_btc(),
            order_side=OrderSide.BUY,
            order_type=OrderType.MARKET,
            quantity=Decimal("0.2"),
            limit_price=None,
            time_in_force=TimeInForce.IOC,
            reduce_only=False,
            max_slippage_bps=100,
        ),
    )
    fills = await adapter.get_fills(session, _SINCE)
    assert fills
    assert all(fill.client_order_id == _CLIENT_ID for fill in fills)
    assert all(fill.exchange_order_id for fill in fills)
