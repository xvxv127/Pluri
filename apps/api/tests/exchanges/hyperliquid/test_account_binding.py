"""One Hyperliquid adapter instance is bound to the first account_ref it sees."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from eth_account import Account
from pydantic import SecretStr
from tests.exchanges.hyperliquid.fixture_info import FixtureInfo, load_json
from tests.exchanges.hyperliquid.sim_venue import SimVenue

from pluri_api.domain.enums import ExchangeEnvironment, OrderSide, OrderType, TimeInForce
from pluri_api.domain.errors import ValidationFailed
from pluri_api.domain.models import Instrument, OrderIntent
from pluri_api.exchanges.hyperliquid.adapter import AGENT_SECRET_NAME, HyperliquidAdapter
from pluri_api.exchanges.hyperliquid.info_client import HyperliquidNetwork
from pluri_api.exchanges.hyperliquid.instruments import parse_universe
from pluri_api.exchanges.hyperliquid.nonce import NonceManager
from pluri_api.exchanges.session import AdapterSession

_MASTER = "0x" + "11" * 20
_KEY = "0x" + ("cd" * 32)
_AGENT = Account.from_key(_KEY).address
_NOW = 1_700_000_000_000
_BOUND = "hyperliquid adapter is bound to a different account"
_ACCOUNT_A = "acct-alpha"
_ACCOUNT_B = "acct-beta"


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


def _session(account_ref: str) -> AdapterSession:
    return AdapterSession(
        account_ref=account_ref,
        exchange_code="hyperliquid",
        environment=ExchangeEnvironment.TESTNET,
        secrets={AGENT_SECRET_NAME: SecretStr(_KEY)},
    )


def _intent() -> OrderIntent:
    return OrderIntent(
        client_order_id="69582900fc6a094d9552f0a70876c722",
        instrument=_btc(),
        order_side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        quantity=Decimal("0.2"),
        limit_price=Decimal("99.9"),
        time_in_force=TimeInForce.GTC,
        reduce_only=False,
    )


def _trading() -> tuple[HyperliquidAdapter, SimVenue]:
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


def _read_only() -> tuple[HyperliquidAdapter, FixtureInfo]:
    info = FixtureInfo()
    adapter = HyperliquidAdapter(HyperliquidNetwork.TESTNET, _MASTER, info)
    return adapter, info


def _assert_safe_refusal(caught: pytest.ExceptionInfo[ValidationFailed]) -> None:
    assert caught.value.message == _BOUND
    text = f"{caught.value!s} {caught.value!r} {caught.value.message}"
    assert _ACCOUNT_A not in text
    assert _ACCOUNT_B not in text
    assert _KEY not in text
    assert _MASTER not in text
    assert AGENT_SECRET_NAME not in text


async def test_same_account_twice_passes() -> None:
    adapter, venue = _trading()
    session = _session(_ACCOUNT_A)
    first = await adapter.get_balances(session)
    second = await adapter.get_balances(session)
    assert first[0].account_ref == _ACCOUNT_A
    assert second[0].account_ref == _ACCOUNT_A
    assert venue.info_calls != []


async def test_second_account_is_refused_on_place_order_with_no_further_calls() -> None:
    adapter, venue = _trading()
    await adapter.place_order(_session(_ACCOUNT_A), _intent())
    info_before = list(venue.info_calls)
    sends_before = venue.action_calls
    with pytest.raises(ValidationFailed) as caught:
        await adapter.place_order(
            _session(_ACCOUNT_B),
            _intent().model_copy(update={"client_order_id": "11" * 16}),
        )
    _assert_safe_refusal(caught)
    assert venue.info_calls == info_before
    assert venue.action_calls == sends_before


async def test_second_account_is_refused_on_cancel_order_with_no_further_calls() -> None:
    adapter, venue = _trading()
    placed = await adapter.place_order(_session(_ACCOUNT_A), _intent())
    assert placed.exchange_order_id is not None
    info_before = list(venue.info_calls)
    sends_before = venue.action_calls
    with pytest.raises(ValidationFailed) as caught:
        await adapter.cancel_order(
            _session(_ACCOUNT_B),
            _btc(),
            "69582900fc6a094d9552f0a70876c722",
        )
    _assert_safe_refusal(caught)
    assert venue.info_calls == info_before
    assert venue.action_calls == sends_before


async def test_second_account_is_refused_on_get_balances_with_no_further_calls() -> None:
    adapter, info = _read_only()
    await adapter.get_balances(_session(_ACCOUNT_A))
    calls_before = len(info.calls)
    with pytest.raises(ValidationFailed) as caught:
        await adapter.get_balances(_session(_ACCOUNT_B))
    _assert_safe_refusal(caught)
    assert len(info.calls) == calls_before


async def test_second_account_is_refused_on_validate_credentials_with_no_further_calls() -> None:
    adapter, venue = _trading()
    check = await adapter.validate_credentials(_session(_ACCOUNT_A))
    assert check.ok is True
    info_before = list(venue.info_calls)
    sends_before = venue.action_calls
    with pytest.raises(ValidationFailed) as caught:
        await adapter.validate_credentials(_session(_ACCOUNT_B))
    _assert_safe_refusal(caught)
    assert venue.info_calls == info_before
    assert venue.action_calls == sends_before


async def test_concurrent_first_calls_with_different_accounts_one_wins() -> None:
    adapter, _info = _read_only()

    async def balances(account_ref: str) -> object:
        try:
            return await adapter.get_balances(_session(account_ref))
        except ValidationFailed as exc:
            return exc

    first, second = await asyncio.gather(balances(_ACCOUNT_A), balances(_ACCOUNT_B))
    results = [first, second]
    winners = [item for item in results if not isinstance(item, ValidationFailed)]
    refused = [item for item in results if isinstance(item, ValidationFailed)]
    assert len(winners) == 1
    assert len(refused) == 1
    assert refused[0].message == _BOUND
    text = f"{refused[0]!s} {refused[0]!r} {refused[0].message}"
    assert _ACCOUNT_A not in text
    assert _ACCOUNT_B not in text
    assert _KEY not in text
