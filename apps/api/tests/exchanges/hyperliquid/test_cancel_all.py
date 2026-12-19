"""Offline Hyperliquid cancel_all. SimVenue only. No network."""

from __future__ import annotations

import asyncio
import copy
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
    def __init__(self) -> None:
        self.calls = 0
        self.fail_on: int | None = None
        self.error: Exception | None = None

    async def ensure_within_limit(self) -> None:
        self.calls += 1
        if self.fail_on is not None and self.calls == self.fail_on and self.error is not None:
            raise self.error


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


def _trading(
    guard: _Guard | None = None,
    info: object | None = None,
) -> tuple[HyperliquidAdapter, SimVenue, _MsClock]:
    clock = _MsClock()
    venue = SimVenue(clock, agent_address=_AGENT)
    venue.set_mid("BTC", Decimal("46027.5"))
    venue.set_mid("ETH", Decimal("3000"))
    adapter = HyperliquidAdapter(
        HyperliquidNetwork.TESTNET,
        _MASTER,
        venue if info is None else info,
        _utc,
        exchange_client=venue,
        nonce_manager=NonceManager(clock),
        skew_guard=_Guard() if guard is None else guard,
        ms_clock=clock,
    )
    return adapter, venue, clock


class _OpenOrdersOverride:
    """SIMULATED info stand-in. Replaces only the frontendOpenOrders reply."""

    SIMULATED = True

    def __init__(self, venue: SimVenue, rows: object) -> None:
        self._venue = venue
        self._rows = rows

    async def post_info(self, request_type: str, **params: object) -> object:
        if request_type == "frontendOpenOrders":
            return copy.deepcopy(self._rows)
        return await self._venue.post_info(request_type, **params)


def _open_row(**overrides: object) -> dict[str, object]:
    raw = load_json("testnet_account/frontendOpenOrders.json")
    assert isinstance(raw, list) and raw and isinstance(raw[0], dict)
    row = copy.deepcopy(raw[0])
    row.update(overrides)
    return row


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


def _seed_many(venue: SimVenue, count: int) -> None:
    for index in range(count):
        venue.seed_open_order(
            "BTC",
            cloid="0x" + _client_id(index + 1),
            price=Decimal("30000"),
            size=Decimal("0.001"),
        )


async def test_cancel_all_unclear_first_batch_then_connect_failure_returns_mixed() -> None:
    adapter, venue, clock = _trading()
    _seed_many(venue, 51)
    venue.arm("drop_reply")
    venue.arm("fail_connect")
    result = await adapter.cancel_all(_session(), None)
    expected = clock.now + _EXPIRES + _CONCLUSIVE
    assert venue.action_calls == 2
    assert len(result.items) == 51
    assert all(item.outcome is CancelOutcome.UNKNOWN for item in result.items[:50])
    assert all(item.conclusive_after_ms == expected for item in result.items[:50])
    assert result.items[50].outcome is CancelOutcome.NOT_SENT
    assert result.items[50].reason == "hyperliquid cancel batch was not sent"


async def test_cancel_all_skew_failure_on_second_batch_marks_later_not_sent() -> None:
    guard = _Guard()
    adapter, venue, _clock = _trading(guard)
    _seed_many(venue, 51)
    guard.fail_on = 2
    guard.error = ValidationFailed("hyperliquid clock skew is too large")
    result = await adapter.cancel_all(_session(), None)
    assert venue.action_calls == 1
    assert all(item.outcome is CancelOutcome.CANCELLED for item in result.items[:50])
    assert result.items[50].outcome is CancelOutcome.NOT_SENT


async def test_cancel_all_instrument_resolution_failure_sends_nothing() -> None:
    adapter, venue, _clock = _trading()
    await _place(adapter, _btc(), 1, "30000")
    before = venue.action_calls

    async def _fail(_symbol: str) -> object:
        raise ValidationFailed("hyperliquid instrument is unknown")

    adapter._perpetual_for_symbol = _fail  # type: ignore[method-assign]
    with pytest.raises(ValidationFailed):
        await adapter.cancel_all(_session(), None)
    assert venue.action_calls == before


async def test_cancel_all_unexpected_error_on_second_batch_marks_later_not_sent() -> None:
    guard = _Guard()
    adapter, venue, _clock = _trading(guard)
    _seed_many(venue, 51)
    guard.fail_on = 2
    guard.error = RuntimeError("injected batch failure")
    result = await adapter.cancel_all(_session(), None)
    assert venue.action_calls == 1
    assert all(item.outcome is CancelOutcome.CANCELLED for item in result.items[:50])
    assert result.items[50].outcome is CancelOutcome.NOT_SENT


async def test_cancel_all_result_keeps_open_orders_read_order_and_unique_ids() -> None:
    adapter, venue, _clock = _trading()
    await _place(adapter, _btc(), 1, "30000")
    await _place(adapter, _eth(), 2, "2000")
    venue.seed_open_order("BTC", cloid=None, price=Decimal("29800"), size=Decimal("0.001"))
    opened = await adapter.get_open_orders(_session())
    result = await adapter.cancel_all(_session(), None)
    assert [item.exchange_order_id for item in result.items] == [
        order.exchange_order_id for order in opened
    ]
    ids = [item.exchange_order_id for item in result.items]
    assert len(ids) == len(set(ids))


async def test_get_open_orders_never_returns_a_spot_or_unknown_coin() -> None:
    venue_clock = _MsClock()
    venue = SimVenue(venue_clock, agent_address=_AGENT)
    info = _OpenOrdersOverride(venue, [_open_row(coin="@107")])
    adapter, _venue, _clock = _trading(info=info)
    with pytest.raises(ValidationFailed) as caught:
        await adapter.get_open_orders(_session())
    assert "could not be read" in caught.value.message or "universe" in caught.value.message
    before = venue.action_calls
    result = await adapter.cancel_all(_session(), None)
    assert result.items == []
    assert result.skipped_unsupported_orders == 1
    assert venue.action_calls == before


async def test_cancel_all_non_string_venue_id_sends_nothing() -> None:
    adapter, venue, _clock = _trading()
    await _place(adapter, _btc(), 1, "30000")
    before = venue.action_calls
    opened = await adapter.get_open_orders(_session())
    dumped = opened[0].model_dump()
    dumped["exchange_order_id"] = 12345
    bad = opened[0].model_construct(**dumped)

    async def _fake_cancel(
        _session: AdapterSession,
        _instrument: Instrument | None,
    ) -> tuple[list, int]:
        return [(bad, 0, _btc())], 0

    adapter._open_orders_for_cancel = _fake_cancel  # type: ignore[method-assign]
    with pytest.raises(ValidationFailed):
        await adapter.cancel_all(_session(), None)
    assert venue.action_calls == before
    assert len(venue.live_orders()) == 1


async def test_cancel_all_trial_item_failure_sends_nothing() -> None:
    adapter, venue, _clock = _trading()
    await _place(adapter, _btc(), 1, "30000")
    before = venue.action_calls

    def _fail(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("trial item failed")

    adapter._cancel_all_item = _fail  # type: ignore[method-assign]
    with pytest.raises(ValidationFailed) as caught:
        await adapter.cancel_all(_session(), None)
    assert caught.value.message == "hyperliquid open order cannot be reported"
    assert venue.action_calls == before
    assert len(venue.live_orders()) == 1


async def test_cancel_all_builder_failure_after_send_marks_current_unknown() -> None:
    adapter, venue, clock = _trading()
    _seed_many(venue, 51)
    original = adapter._cancel_all_item
    calls = {"n": 0}
    trial_calls = 51 * 4

    def _fail_first_real(*args: object, **kwargs: object) -> object:
        calls["n"] += 1
        if calls["n"] == trial_calls + 1:
            raise RuntimeError("builder failed after send")
        return original(*args, **kwargs)

    adapter._cancel_all_item = _fail_first_real  # type: ignore[method-assign]
    result = await adapter.cancel_all(_session(), None)
    expected = clock.now + _EXPIRES + _CONCLUSIVE
    assert venue.action_calls == 1
    assert len(result.items) == 51
    assert all(item.outcome is CancelOutcome.UNKNOWN for item in result.items[:50])
    assert all(item.conclusive_after_ms == expected for item in result.items[:50])
    assert result.items[50].outcome is CancelOutcome.NOT_SENT
    assert result.items[50].reason == "hyperliquid cancel batch was not sent"


async def test_cancel_all_unknown_builder_failure_sets_local_unresolved() -> None:
    adapter, venue, _clock = _trading()
    _seed_many(venue, 51)
    original = adapter._cancel_all_item
    calls = {"n": 0}
    trial_calls = 51 * 4

    def _fail_real_and_unknown(*args: object, **kwargs: object) -> object:
        calls["n"] += 1
        if calls["n"] <= trial_calls:
            return original(*args, **kwargs)
        outcome = args[2] if len(args) > 2 else kwargs.get("outcome")
        if outcome is CancelOutcome.CANCELLED or outcome is CancelOutcome.UNKNOWN:
            raise RuntimeError("builder failed after send")
        return original(*args, **kwargs)

    adapter._cancel_all_item = _fail_real_and_unknown  # type: ignore[method-assign]
    result = await adapter.cancel_all(_session(), None)
    assert result.local_unresolved is True
    assert venue.action_calls == 1


async def test_cancel_all_two_concurrent_calls_send_once() -> None:
    adapter, venue, _clock = _trading()
    await _place(adapter, _btc(), 1, "30000")
    await _place(adapter, _btc(), 2, "29900")
    await _place(adapter, _btc(), 3, "29800")
    before = venue.action_calls
    first, second = await asyncio.gather(
        adapter.cancel_all(_session(), None),
        adapter.cancel_all(_session(), None),
    )
    results = [first, second]
    cancelled = [item for item in results if len(item.items) == 3]
    empty = [item for item in results if item.items == []]
    assert venue.action_calls == before + 1
    assert len(cancelled) == 1
    assert all(item.outcome is CancelOutcome.CANCELLED for item in cancelled[0].items)
    assert len(empty) == 1
    assert venue.live_orders() == []


async def test_cancel_all_failed_read_releases_the_lock() -> None:
    adapter, venue, _clock = _trading()
    await _place(adapter, _btc(), 1, "30000")
    original = adapter._open_orders_for_cancel
    calls = {"n": 0}

    async def _fail_once(
        session: AdapterSession,
        instrument: Instrument | None,
    ) -> tuple[list, int]:
        calls["n"] += 1
        if calls["n"] == 1:
            raise ExchangeDown("hyperliquid exchange is unavailable")
        return await original(session, instrument)

    adapter._open_orders_for_cancel = _fail_once  # type: ignore[method-assign]
    with pytest.raises(ExchangeDown):
        await adapter.cancel_all(_session(), None)
    result = await adapter.cancel_all(_session(), None)
    assert len(result.items) == 1
    assert result.items[0].outcome is CancelOutcome.CANCELLED
    assert venue.live_orders() == []


async def test_cancel_all_five_concurrent_calls_send_no_more_than_one_call() -> None:
    adapter, venue, _clock = _trading()
    await _place(adapter, _btc(), 1, "30000")
    await _place(adapter, _btc(), 2, "29900")
    await _place(adapter, _btc(), 3, "29800")
    before = venue.action_calls
    results = await asyncio.gather(
        *[adapter.cancel_all(_session(), None) for _ in range(5)]
    )
    assert venue.action_calls == before + 1
    assert sum(len(item.items) for item in results) == 3
    assert venue.live_orders() == []


async def test_cancel_all_adapter_holds_no_per_call_batch_state() -> None:
    adapter, venue, _clock = _trading()
    await _place(adapter, _btc(), 1, "30000")
    venue.arm("drop_reply")
    other, other_venue, _other_clock = _trading()
    await other.place_order(
        _session(),
        _intent(_btc(), _client_id(2), "29900"),
    )
    first, second = await asyncio.gather(
        adapter.cancel_all(_session(), None),
        other.cancel_all(_session(), None),
    )
    assert first.items[0].outcome is CancelOutcome.UNKNOWN
    assert second.items[0].outcome is CancelOutcome.CANCELLED
    assert not any(name.startswith("_cancel_batch_") for name in vars(adapter))
    assert not any(name.startswith("_cancel_batch_") for name in vars(other))
    assert other_venue.live_orders() == []


async def test_get_open_orders_never_returns_an_order_without_a_venue_id() -> None:
    venue_clock = _MsClock()
    venue = SimVenue(venue_clock, agent_address=_AGENT)
    row = _open_row()
    del row["oid"]
    info = _OpenOrdersOverride(venue, [row])
    adapter, _venue, _clock = _trading(info=info)
    with pytest.raises(ValidationFailed) as caught:
        await adapter.get_open_orders(_session())
    assert caught.value.message == "hyperliquid frontendOpenOrders response could not be read"
    before = venue.action_calls
    with pytest.raises(ValidationFailed):
        await adapter.cancel_all(_session(), None)
    assert venue.action_calls == before


class _OpenOrdersPlus:
    """SIMULATED info stand-in. Appends extra frontendOpenOrders rows."""

    SIMULATED = True

    def __init__(self, venue: SimVenue, extra: list[object]) -> None:
        self._venue = venue
        self._extra = extra

    async def post_info(self, request_type: str, **params: object) -> object:
        raw = await self._venue.post_info(request_type, **params)
        if request_type != "frontendOpenOrders":
            return raw
        assert isinstance(raw, list)
        return [*raw, *copy.deepcopy(self._extra)]


async def test_cancel_all_cancels_perps_and_counts_a_spot_row() -> None:
    adapter, venue, _clock = _trading()
    adapter._info = _OpenOrdersPlus(venue, [_open_row(coin="@107", oid=91001)])
    await _place(adapter, _btc(), 1, "30000")
    await _place(adapter, _eth(), 2, "2000")
    before = venue.action_calls
    result = await adapter.cancel_all(_session(), None)
    assert venue.action_calls == before + 1
    assert len(result.items) == 2
    assert all(item.outcome is CancelOutcome.CANCELLED for item in result.items)
    assert result.skipped_unsupported_orders == 1
    assert venue.live_orders() == []


async def test_cancel_all_only_a_spot_row_sends_nothing() -> None:
    venue_clock = _MsClock()
    venue = SimVenue(venue_clock, agent_address=_AGENT)
    info = _OpenOrdersOverride(venue, [_open_row(coin="PURR/USDC")])
    adapter, _venue, _clock = _trading(info=info)
    result = await adapter.cancel_all(_session(), None)
    assert result.items == []
    assert result.skipped_unsupported_orders == 1
    assert venue.action_calls == 0


async def test_cancel_all_counts_a_builder_dex_coin_without_crashing() -> None:
    venue_clock = _MsClock()
    venue = SimVenue(venue_clock, agent_address=_AGENT)
    info = _OpenOrdersOverride(venue, [_open_row(coin="xyz:XYZ100")])
    adapter, _venue, _clock = _trading(info=info)
    result = await adapter.cancel_all(_session(), None)
    assert result.items == []
    assert result.skipped_unsupported_orders == 1
    assert venue.action_calls == 0


async def test_cancel_all_instrument_filter_ignores_a_spot_row() -> None:
    adapter, venue, _clock = _trading()
    adapter._info = _OpenOrdersPlus(venue, [_open_row(coin="@107", oid=91002)])
    await _place(adapter, _btc(), 1, "30000")
    await _place(adapter, _eth(), 2, "2000")
    result = await adapter.cancel_all(_session(), _btc())
    assert [item.instrument.canonical_symbol for item in result.items] == ["BTC"]
    assert result.items[0].outcome is CancelOutcome.CANCELLED
    assert result.skipped_unsupported_orders == 0
    leftover = venue.live_orders()
    assert len(leftover) == 1
    assert leftover[0].coin == "ETH"


async def test_cancel_all_reloads_universe_before_skipping_a_missing_coin() -> None:
    adapter, venue, _clock = _trading()
    await adapter.list_instruments(_session())
    await _place(adapter, _eth(), 1, "2000")
    adapter._by_coin.pop("ETH", None)
    adapter._by_perp.pop("ETH", None)
    before = venue.action_calls
    result = await adapter.cancel_all(_session(), None)
    assert venue.action_calls == before + 1
    assert len(result.items) == 1
    assert result.items[0].instrument.canonical_symbol == "ETH"
    assert result.items[0].outcome is CancelOutcome.CANCELLED
    assert result.skipped_unsupported_orders == 0
    assert venue.live_orders() == []


async def test_cancel_all_malformed_row_fails_closed_with_zero_sends() -> None:
    venue_clock = _MsClock()
    venue = SimVenue(venue_clock, agent_address=_AGENT)
    row = _open_row()
    del row["oid"]
    info = _OpenOrdersOverride(venue, [row])
    adapter, _venue, _clock = _trading(info=info)
    before = venue.action_calls
    with pytest.raises(ValidationFailed):
        await adapter.cancel_all(_session(), None)
    assert venue.action_calls == before


async def test_cancel_all_skipped_count_survives_second_batch_connect_failure() -> None:
    adapter, venue, _clock = _trading()
    adapter._info = _OpenOrdersPlus(venue, [_open_row(coin="@107", oid=91003)])
    _seed_many(venue, 51)
    venue.arm("fail_connect", after=1)
    result = await adapter.cancel_all(_session(), None)
    assert result.skipped_unsupported_orders == 1
    cancelled = [item for item in result.items if item.outcome is CancelOutcome.CANCELLED]
    not_sent = [item for item in result.items if item.outcome is CancelOutcome.NOT_SENT]
    assert len(cancelled) == 50
    assert len(not_sent) == 1


async def test_cancel_all_skipped_count_survives_drop_reply() -> None:
    adapter, venue, _clock = _trading()
    adapter._info = _OpenOrdersPlus(venue, [_open_row(coin="@107", oid=91004)])
    await _place(adapter, _btc(), 1, "30000")
    venue.arm("drop_reply")
    result = await adapter.cancel_all(_session(), None)
    assert result.skipped_unsupported_orders == 1
    assert result.items
    assert all(item.outcome is CancelOutcome.UNKNOWN for item in result.items)


async def test_cancel_all_skipped_count_survives_trial_item_failure() -> None:
    adapter, venue, _clock = _trading()
    adapter._info = _OpenOrdersPlus(venue, [_open_row(coin="@107", oid=91005)])
    await _place(adapter, _btc(), 1, "30000")
    before = venue.action_calls
    original = adapter._cancel_all_item

    def _fail(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("trial item failed")

    adapter._cancel_all_item = _fail  # type: ignore[method-assign]
    with pytest.raises(ValidationFailed) as caught:
        await adapter.cancel_all(_session(), None)
    assert caught.value.message == "hyperliquid open order cannot be reported"
    assert venue.action_calls == before
    adapter._cancel_all_item = original  # type: ignore[method-assign]
    result = await adapter.cancel_all(_session(), None)
    assert result.skipped_unsupported_orders == 1
    assert len(result.items) == 1
    assert result.items[0].outcome is CancelOutcome.CANCELLED
