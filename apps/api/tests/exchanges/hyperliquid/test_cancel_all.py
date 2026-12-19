"""Offline Hyperliquid cancel_all. SimVenue only. No network."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from eth_account import Account
from pydantic import SecretStr
from tests.exchanges.hyperliquid.fixture_info import load_json
from tests.exchanges.hyperliquid.sim_venue import SimVenue

from pluri_api.domain.enums import (
    CancelOutcome,
    ExchangeEnvironment,
    OrderSide,
    OrderType,
    TimeInForce,
)
from pluri_api.domain.errors import ExchangeDown, ValidationFailed
from pluri_api.domain.models import Instrument, OrderIntent
from pluri_api.exchanges.hyperliquid.adapter import AGENT_SECRET_NAME, HyperliquidAdapter
from pluri_api.exchanges.hyperliquid.info_client import HyperliquidNetwork, info_weight
from pluri_api.exchanges.hyperliquid.instruments import parse_universe
from pluri_api.exchanges.hyperliquid.ledger import LedgerState
from pluri_api.exchanges.hyperliquid.nonce import NonceManager
from pluri_api.exchanges.session import AdapterSession

_MASTER = "0x" + "11" * 20
_KEY = "0x" + ("cd" * 32)
_AGENT = Account.from_key(_KEY).address
_NOW = 1_700_000_000_000
_EXPIRES = 8000
_CONCLUSIVE = 10_000
_AUTH_FAIL_ADDRESS = "0x" + ("11" * 20)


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


def _instrument(coin: str) -> Instrument:
    raw = load_json("testnet/meta.json")
    assert isinstance(raw, dict)
    for item in parse_universe(raw):
        if item.instrument.venue_symbol == coin:
            return item.instrument
    raise AssertionError(f"{coin} is missing from the recorded universe")


def _btc() -> Instrument:
    return _instrument("BTC")


def _eth() -> Instrument:
    return _instrument("ETH")


def _session(*, account_ref: str = "acct-1", secret: str | None = _KEY) -> AdapterSession:
    secrets = {} if secret is None else {AGENT_SECRET_NAME: SecretStr(secret)}
    return AdapterSession(
        account_ref=account_ref,
        exchange_code="hyperliquid",
        environment=ExchangeEnvironment.TESTNET,
        secrets=secrets,
    )


def _trading() -> tuple[HyperliquidAdapter, SimVenue, _MsClock]:
    clock = _MsClock()
    venue = SimVenue(clock, agent_address=_AGENT)
    venue.set_mid("BTC", Decimal("46027.5"))
    venue.set_mid("ETH", Decimal("3000"))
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


def _client_id(index: int) -> str:
    return f"{index:032x}"


def _intent(instrument: Instrument, client_id: str, price: str) -> OrderIntent:
    return OrderIntent.model_validate(
        {
            "client_order_id": client_id,
            "instrument": instrument,
            "order_side": OrderSide.BUY,
            "order_type": OrderType.LIMIT,
            "quantity": Decimal("0.01") if instrument.venue_symbol == "ETH" else Decimal("0.001"),
            "limit_price": Decimal(price),
            "time_in_force": TimeInForce.GTC,
            "reduce_only": False,
        }
    )


def _hidden(text: str) -> None:
    assert _KEY not in text
    assert _KEY[2:] not in text
    assert _MASTER not in text
    assert _MASTER[2:] not in text
    assert _AGENT not in text
    assert _AGENT[2:] not in text
    assert _AUTH_FAIL_ADDRESS not in text


async def _place(
    adapter: HyperliquidAdapter,
    instrument: Instrument,
    index: int,
    price: str,
) -> None:
    await adapter.place_order(_session(), _intent(instrument, _client_id(index), price))


async def test_cancel_all_with_nothing_open_sends_nothing() -> None:
    adapter, venue, _clock = _trading()
    result = await adapter.cancel_all(_session(), None)
    assert result.items == []
    assert result.local_unresolved is False
    assert venue.action_calls == 0


async def test_cancel_all_cancels_website_and_pluri_orders_in_one_send() -> None:
    adapter, venue, _clock = _trading()
    await _place(adapter, _btc(), 1, "30000")
    await _place(adapter, _btc(), 2, "29900")
    venue.seed_open_order("BTC", cloid=None, price=Decimal("29800"), size=Decimal("0.001"))
    before = venue.action_calls
    result = await adapter.cancel_all(_session(), None)
    assert venue.action_calls == before + 1
    assert len(result.items) == 3
    assert all(item.outcome is CancelOutcome.CANCELLED for item in result.items)
    assert any(item.client_order_id is None for item in result.items)
    assert venue.live_orders() == []


async def test_cancel_all_instrument_filter_cancels_only_that_instrument() -> None:
    adapter, venue, _clock = _trading()
    await _place(adapter, _btc(), 1, "30000")
    await _place(adapter, _eth(), 2, "2000")
    result = await adapter.cancel_all(_session(), _btc())
    assert [item.instrument.canonical_symbol for item in result.items] == ["BTC"]
    assert result.items[0].outcome is CancelOutcome.CANCELLED
    leftover = venue.live_orders()
    assert len(leftover) == 1
    assert leftover[0].coin == "ETH"


async def test_cancel_all_maps_one_rejected_order_and_cancels_the_rest() -> None:
    adapter, venue, _clock = _trading()
    await _place(adapter, _btc(), 1, "30000")
    await _place(adapter, _btc(), 2, "29900")
    await _place(adapter, _btc(), 3, "29800")
    venue.arm("cancel_one_fails")
    result = await adapter.cancel_all(_session(), None)
    outcomes = [item.outcome for item in result.items]
    assert outcomes.count(CancelOutcome.REJECTED) == 1
    assert outcomes.count(CancelOutcome.CANCELLED) == 2
    rejected = next(item for item in result.items if item.outcome is CancelOutcome.REJECTED)
    assert rejected.reason is not None
    assert rejected.reason != ""
    assert len(venue.live_orders()) == 1


async def test_cancel_all_drop_reply_is_unknown_with_exact_conclusive_time() -> None:
    adapter, venue, clock = _trading()
    await _place(adapter, _btc(), 1, "30000")
    await _place(adapter, _btc(), 2, "29900")
    before = venue.action_calls
    venue.arm("drop_reply")
    result = await adapter.cancel_all(_session(), None)
    assert venue.action_calls == before + 1
    expected = clock.now + _EXPIRES + _CONCLUSIVE
    assert result.items
    assert all(item.outcome is CancelOutcome.UNKNOWN for item in result.items)
    assert all(item.conclusive_after_ms == expected for item in result.items)


async def test_cancel_all_wrong_count_reply_is_unknown() -> None:
    adapter, venue, clock = _trading()
    await _place(adapter, _btc(), 1, "30000")
    await _place(adapter, _btc(), 2, "29900")
    venue.arm("wrong_count")
    result = await adapter.cancel_all(_session(), None)
    expected = clock.now + _EXPIRES + _CONCLUSIVE
    assert all(item.outcome is CancelOutcome.UNKNOWN for item in result.items)
    assert all(item.conclusive_after_ms == expected for item in result.items)


async def test_cancel_all_splits_120_orders_into_three_sends() -> None:
    adapter, venue, _clock = _trading()
    for index in range(120):
        venue.seed_open_order(
            "BTC",
            cloid="0x" + _client_id(index + 1),
            price=Decimal("30000"),
            size=Decimal("0.001"),
        )
    result = await adapter.cancel_all(_session(), None)
    assert venue.action_calls == 3
    assert len(result.items) == 120
    assert all(item.outcome is CancelOutcome.CANCELLED for item in result.items)


async def test_cancel_all_open_orders_read_failure_sends_nothing() -> None:
    adapter, venue, _clock = _trading()
    await _place(adapter, _btc(), 1, "30000")
    before = venue.action_calls
    venue.info_fail("frontendOpenOrders", after=0)
    with pytest.raises(ExchangeDown):
        await adapter.cancel_all(_session(), None)
    assert venue.action_calls == before
    assert len(venue.live_orders()) == 1


async def test_cancel_all_connect_failure_on_first_batch_raises() -> None:
    adapter, venue, _clock = _trading()
    await _place(adapter, _btc(), 1, "30000")
    before = venue.action_calls
    venue.arm("fail_connect")
    with pytest.raises(ExchangeDown):
        await adapter.cancel_all(_session(), None)
    assert venue.action_calls == before + 1
    assert len(venue.live_orders()) == 1


async def test_cancel_all_connect_failure_on_second_batch_marks_later_not_sent() -> None:
    adapter, venue, _clock = _trading()
    for index in range(120):
        venue.seed_open_order(
            "BTC",
            cloid="0x" + _client_id(index + 1),
            price=Decimal("30000"),
            size=Decimal("0.001"),
        )
    venue.arm("fail_connect", after=1)
    result = await adapter.cancel_all(_session(), None)
    assert venue.action_calls == 2
    cancelled = [item for item in result.items if item.outcome is CancelOutcome.CANCELLED]
    not_sent = [item for item in result.items if item.outcome is CancelOutcome.NOT_SENT]
    assert len(cancelled) == 50
    assert len(not_sent) == 70
    assert all(item.reason == "hyperliquid cancel batch was not sent" for item in not_sent)
    assert len(venue.live_orders()) == 70


async def test_cancel_all_top_level_rejection_is_rejected_with_redacted_text() -> None:
    adapter, venue, _clock = _trading()
    await _place(adapter, _btc(), 1, "30000")
    await _place(adapter, _btc(), 2, "29900")
    venue.arm("auth_fail")
    result = await adapter.cancel_all(_session(), None)
    assert result.items
    assert all(item.outcome is CancelOutcome.REJECTED for item in result.items)
    for item in result.items:
        assert item.reason is not None
        assert "0x<redacted>" in item.reason
        _hidden(item.reason)
    assert len(venue.live_orders()) == 2


async def test_cancel_all_local_unresolved_follows_the_ledger() -> None:
    adapter, venue, _clock = _trading()
    await _place(adapter, _btc(), 1, "30000")
    quiet = await adapter.cancel_all(_session(), None)
    assert quiet.local_unresolved is False
    fingerprint = ("BTC-USD", "BUY", "LIMIT", "0.001", "30000", "GTC", False, "")
    adapter._ledger.reserve("acct-1", _client_id(99), fingerprint)
    venue.seed_open_order("BTC", cloid=None, price=Decimal("29800"), size=Decimal("0.001"))
    sending = await adapter.cancel_all(_session(), None)
    assert sending.local_unresolved is True
    entry = adapter._ledger.get("acct-1", _client_id(99))
    assert entry is not None
    entry.state = LedgerState.UNRESOLVED
    venue.seed_open_order("BTC", cloid=None, price=Decimal("29700"), size=Decimal("0.001"))
    unresolved = await adapter.cancel_all(_session(), None)
    assert unresolved.local_unresolved is True
    entry.state = LedgerState.PLACED
    venue.seed_open_order("BTC", cloid=None, price=Decimal("29600"), size=Decimal("0.001"))
    placed = await adapter.cancel_all(_session(), None)
    assert placed.local_unresolved is False


async def test_cancel_all_refuses_a_different_account_and_a_missing_secret() -> None:
    adapter, venue, _clock = _trading()
    await adapter.get_open_orders(_session())
    with pytest.raises(ValidationFailed) as other:
        await adapter.cancel_all(_session(account_ref="acct-2"), None)
    _hidden(str(other.value))
    _hidden(repr(other.value))
    with pytest.raises(ValidationFailed) as missing:
        await adapter.cancel_all(_session(secret=None), None)
    _hidden(str(missing.value))
    _hidden(repr(missing.value))
    assert venue.action_calls == 0


async def test_cancel_all_refuses_an_instrument_from_another_exchange() -> None:
    adapter, venue, _clock = _trading()
    foreign = _btc().model_copy(update={"exchange_code": "other"})
    with pytest.raises(ValidationFailed):
        await adapter.cancel_all(_session(), foreign)
    assert venue.action_calls == 0


def test_cancel_all_weight_matches_the_declared_formula() -> None:
    adapter, _venue, _clock = _trading()
    remaining = 5000
    actions = 0
    while remaining > 0:
        size = 50 if remaining > 50 else remaining
        actions += 1 + size // 40
        remaining -= size
    expected = (
        info_weight("userAbstraction")
        + info_weight("frontendOpenOrders")
        + info_weight("meta")
        + actions
    )
    assert adapter.rate_limits.default_request_weights["cancel_all"] == expected
    assert adapter.capabilities.supports_cancel_all is True
