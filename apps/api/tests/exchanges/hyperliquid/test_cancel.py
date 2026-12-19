"""Offline Hyperliquid cancel and credential checks. Fake clients. No network."""

from __future__ import annotations

import asyncio
import copy
from datetime import UTC, datetime, timedelta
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
from pluri_api.domain.errors import (
    ExchangeDown,
    ExchangeRejected,
    NotSupported,
    RateLimited,
    UnknownOutcome,
    ValidationFailed,
)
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
_CLIENT_ID = "69582900fc6a094d9552f0a70876c722"
_NOW_MS = 1_700_000_000_000
_CLOCK = datetime(2026, 12, 18, tzinfo=UTC)
_RESTING = load_json("exchange_replies/A_place.json")
_CANCEL_OK = load_json("exchange_replies/A_cancel_cloid.json")
_CANCEL_ERR = load_json("exchange_replies/A_cancel_cloid_again.json")
_OPEN = load_json("exchange_replies/A_orderStatus_cloid.json")
_UNKNOWN = load_json("testnet_account/orderStatus_unknown_oid.json")
_AGENTS = load_json("testnet_account/extraAgents.json")


class _MsClock:
    def __init__(self, now: int = _NOW_MS) -> None:
        self.now = now

    def __call__(self) -> int:
        return self.now


class _Guard:
    def __init__(self) -> None:
        self.error: Exception | None = None

    async def ensure_within_limit(self) -> None:
        if self.error is not None:
            raise self.error


class _Exchange:
    def __init__(self) -> None:
        self.calls: list[tuple[object, int, object, int | None]] = []
        self.reply: object = _CANCEL_OK
        self.error: Exception | None = None
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()

    async def post_action(
        self,
        action: object,
        nonce: int,
        signature: object,
        expires_after: int | None = None,
    ) -> dict[str, object]:
        self.calls.append((action, nonce, signature, expires_after))
        self.started.set()
        await self.release.wait()
        if self.error is not None:
            raise self.error
        if not isinstance(self.reply, dict):
            raise RuntimeError("stand-in reply is not an object")
        return self.reply


def _utc() -> datetime:
    return _CLOCK


def _btc() -> Instrument:
    raw = load_json("testnet/meta.json")
    assert isinstance(raw, dict)
    for item in parse_universe(raw):
        if item.instrument.venue_symbol == "BTC":
            return item.instrument
    raise AssertionError("BTC is missing from the recorded universe")


def _matic() -> Instrument:
    raw = load_json("testnet/meta.json")
    assert isinstance(raw, dict)
    for item in parse_universe(raw):
        if item.instrument.venue_symbol == "MATIC":
            return item.instrument
    raise AssertionError("MATIC is missing from the recorded universe")


def _session(*, secret: str | None = _KEY) -> AdapterSession:
    secrets = {} if secret is None else {AGENT_SECRET_NAME: SecretStr(secret)}
    return AdapterSession(
        account_ref="acct-1",
        exchange_code="hyperliquid",
        environment=ExchangeEnvironment.TESTNET,
        secrets=secrets,
    )


def _intent() -> OrderIntent:
    return OrderIntent(
        client_order_id=_CLIENT_ID,
        instrument=_btc(),
        order_side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        quantity=Decimal("0.001"),
        limit_price=Decimal("30000"),
        time_in_force=TimeInForce.GTC,
        reduce_only=False,
    )


def _status(raw: object, status: str, remaining: str) -> dict[str, object]:
    payload = copy.deepcopy(raw)
    assert isinstance(payload, dict)
    order = payload["order"]
    assert isinstance(order, dict)
    body = order["order"]
    assert isinstance(body, dict)
    body["cloid"] = "0x" + _CLIENT_ID
    body["sz"] = remaining
    order["status"] = status
    return payload


def _trading(
    info: FixtureInfo | None = None,
    exchange: _Exchange | None = None,
    guard: _Guard | None = None,
) -> tuple[HyperliquidAdapter, FixtureInfo, _Exchange, _Guard, _MsClock]:
    client = info or FixtureInfo()
    venue = exchange or _Exchange()
    skew = guard or _Guard()
    ms = _MsClock()
    adapter = HyperliquidAdapter(
        HyperliquidNetwork.TESTNET,
        _MASTER,
        client,
        _utc,
        exchange_client=venue,
        nonce_manager=NonceManager(ms),
        skew_guard=skew,
        ms_clock=ms,
    )
    return adapter, client, venue, skew, ms


def _agents(valid_until: datetime, address: str = _AGENT) -> list[dict[str, object]]:
    assert isinstance(_AGENTS, list)
    row = copy.deepcopy(_AGENTS[0])
    assert isinstance(row, dict)
    row["address"] = address
    row["validUntil"] = int(valid_until.timestamp() * 1000)
    return [row]


def _assert_safe(value: object) -> None:
    text = f"{value!s}{value!r}"
    if hasattr(value, "model_dump"):
        text += str(value.model_dump())
    if hasattr(value, "message"):
        text += str(value.message)
    assert _KEY not in text
    assert ("cd" * 32) not in text
    assert _AGENT.lower() not in text.lower()
    assert _AGENT[2:].lower() not in text.lower()


async def test_successful_cancel_looks_up_once_and_returns_venue_state() -> None:
    adapter, info, venue, _guard, clock = _trading()
    info.order_status["0x" + _CLIENT_ID] = _status(_OPEN, "canceled", "0.00039")
    order = await adapter.cancel_order(_session(), _btc(), _CLIENT_ID)
    assert order.status is OrderStatus.CANCELLED
    assert order.client_order_id == _CLIENT_ID
    assert len(venue.calls) == 1
    assert venue.calls[0][3] == clock.now + 8000
    action = venue.calls[0][0]
    assert isinstance(action, dict)
    assert action["type"] == "cancelByCloid"
    lookups = [params for name, params in info.calls if name == "orderStatus"]
    assert len(lookups) == 1
    _assert_safe(order)


async def test_success_lookup_failure_propagates() -> None:
    adapter, info, venue, _guard, clock = _trading()
    info.fail_after["orderStatus"] = 0
    info.fail_error = ExchangeDown("hyperliquid is unavailable")
    with pytest.raises(UnknownOutcome) as caught:
        await adapter.cancel_order(_session(), _btc(), _CLIENT_ID)
    assert caught.value.conclusive_after_ms == clock.now + 8000 + 10000
    assert caught.value.message == "hyperliquid exchange outcome is unknown"
    assert len(venue.calls) == 1
    _assert_safe(caught.value)


@pytest.mark.parametrize(
    ("status", "remaining", "expected"),
    [
        ("filled", "0.0", OrderStatus.FILLED),
        ("canceled", "0.00039", OrderStatus.CANCELLED),
    ],
)
async def test_ambiguous_error_returns_a_terminal_lookup(
    status: str, remaining: str, expected: OrderStatus
) -> None:
    adapter, info, venue, *_rest = _trading()
    venue.reply = _CANCEL_ERR
    info.order_status["0x" + _CLIENT_ID] = _status(_OPEN, status, remaining)
    order = await adapter.cancel_order(_session(), _btc(), _CLIENT_ID)
    assert order.status is expected
    assert len(venue.calls) == 1


async def test_ambiguous_error_still_open_is_rejected() -> None:
    adapter, info, venue, *_rest = _trading()
    venue.reply = _CANCEL_ERR
    info.order_status["0x" + _CLIENT_ID] = _status(_OPEN, "open", "0.00039")
    with pytest.raises(ExchangeRejected) as caught:
        await adapter.cancel_order(_session(), _btc(), _CLIENT_ID)
    assert "never placed" in caught.value.exchange_text
    assert len(venue.calls) == 1
    _assert_safe(caught.value)


async def test_ambiguous_error_not_found_is_never_proof_of_absence() -> None:
    adapter, info, venue, _guard, clock = _trading()
    venue.reply = _CANCEL_ERR
    info.order_status["0x" + _CLIENT_ID] = _UNKNOWN
    with pytest.raises(UnknownOutcome) as caught:
        await adapter.cancel_order(_session(), _btc(), _CLIENT_ID)
    assert caught.value.conclusive_after_ms == clock.now + 8000 + 10000
    assert caught.value.message == "hyperliquid exchange outcome is unknown"
    assert len(venue.calls) == 1
    _assert_safe(caught.value)


async def test_top_level_err_does_not_look_up() -> None:
    adapter, info, venue, *_rest = _trading()
    venue.error = ExchangeRejected("Action already expired", "hyperliquid", "err")
    with pytest.raises(ExchangeRejected, match="Action already expired"):
        await adapter.cancel_order(_session(), _btc(), _CLIENT_ID)
    assert len(venue.calls) == 1
    assert all(name != "orderStatus" for name, _params in info.calls)


@pytest.mark.parametrize(
    "error",
    [
        UnknownOutcome("hyperliquid exchange outcome is unknown"),
        RateLimited("hyperliquid exchange rate limit was hit"),
        RuntimeError("stand-in failure"),
    ],
)
async def test_unclear_cancel_is_not_retried(error: Exception) -> None:
    adapter, _info, venue, _guard, clock = _trading()
    venue.error = error
    expected = RateLimited if isinstance(error, RateLimited) else UnknownOutcome
    with pytest.raises(expected) as caught:
        await adapter.cancel_order(_session(), _btc(), _CLIENT_ID)
    if isinstance(caught.value, UnknownOutcome):
        assert caught.value.conclusive_after_ms == clock.now + 8000 + 10000
    assert len(venue.calls) == 1


async def test_unrecognised_cancel_reply_is_unknown_and_not_retried() -> None:
    adapter, _info, venue, _guard, clock = _trading()
    venue.reply = {"status": "ok", "response": {"type": "cancel", "data": {"statuses": [{}]}}}
    with pytest.raises(UnknownOutcome) as caught:
        await adapter.cancel_order(_session(), _btc(), _CLIENT_ID)
    assert caught.value.conclusive_after_ms == clock.now + 8000 + 10000
    assert len(venue.calls) == 1


async def test_connect_failure_after_send_is_unknown() -> None:
    adapter, _info, venue, _guard, clock = _trading()
    venue.error = ExchangeDown("hyperliquid exchange is unavailable")
    with pytest.raises(UnknownOutcome) as caught:
        await adapter.cancel_order(_session(), _btc(), _CLIENT_ID)
    assert caught.value.conclusive_after_ms == clock.now + 8000 + 10000
    assert len(venue.calls) == 1


async def test_skew_failure_sends_nothing() -> None:
    adapter, _info, venue, guard, _clock = _trading()
    guard.error = ExchangeDown("exchange clock could not be measured")
    with pytest.raises(ExchangeDown):
        await adapter.cancel_order(_session(), _btc(), _CLIENT_ID)
    assert venue.calls == []


async def test_pre_send_universe_failure_stays_exchange_down() -> None:
    adapter, info, venue, *_rest = _trading()
    info.fail_after["meta"] = 0
    info.fail_error = ExchangeDown("hyperliquid is unavailable")
    with pytest.raises(ExchangeDown):
        await adapter.cancel_order(_session(), _btc(), _CLIENT_ID)
    assert venue.calls == []


async def test_pre_send_bad_key_stays_validation_failed() -> None:
    adapter, _info, venue, *_rest = _trading()
    with pytest.raises(ValidationFailed):
        await adapter.cancel_order(_session(secret="not-a-key"), _btc(), _CLIENT_ID)
    assert venue.calls == []


async def test_lookup_unreadable_after_success_is_unknown() -> None:
    adapter, info, venue, _guard, clock = _trading()
    info.order_status["0x" + _CLIENT_ID] = {"status": "order"}
    with pytest.raises(UnknownOutcome) as caught:
        await adapter.cancel_order(_session(), _btc(), _CLIENT_ID)
    assert caught.value.conclusive_after_ms == clock.now + 8000 + 10000
    assert len(venue.calls) == 1


async def test_lookup_none_after_success_is_unknown() -> None:
    adapter, info, venue, _guard, clock = _trading()
    info.order_status["0x" + _CLIENT_ID] = _UNKNOWN
    with pytest.raises(UnknownOutcome) as caught:
        await adapter.cancel_order(_session(), _btc(), _CLIENT_ID)
    assert caught.value.conclusive_after_ms == clock.now + 8000 + 10000
    assert len(venue.calls) == 1


async def test_lookup_open_after_success_is_unknown() -> None:
    adapter, info, venue, _guard, clock = _trading()
    info.order_status["0x" + _CLIENT_ID] = _status(_OPEN, "open", "0.00039")
    with pytest.raises(UnknownOutcome) as caught:
        await adapter.cancel_order(_session(), _btc(), _CLIENT_ID)
    assert caught.value.conclusive_after_ms == clock.now + 8000 + 10000
    assert len(venue.calls) == 1


async def test_lookup_unknown_after_error_reply_is_unknown() -> None:
    adapter, info, venue, _guard, clock = _trading()
    venue.reply = _CANCEL_ERR
    info.order_status["0x" + _CLIENT_ID] = _status(_OPEN, "triggered", "0.00039")
    with pytest.raises(UnknownOutcome) as caught:
        await adapter.cancel_order(_session(), _btc(), _CLIENT_ID)
    assert caught.value.conclusive_after_ms == clock.now + 8000 + 10000
    assert len(venue.calls) == 1


async def test_lookup_open_after_error_reply_is_rejected() -> None:
    adapter, info, venue, *_rest = _trading()
    venue.reply = _CANCEL_ERR
    info.order_status["0x" + _CLIENT_ID] = _status(_OPEN, "open", "0.00039")
    with pytest.raises(ExchangeRejected) as caught:
        await adapter.cancel_order(_session(), _btc(), _CLIENT_ID)
    assert "never placed" in caught.value.exchange_text
    assert len(venue.calls) == 1


@pytest.mark.parametrize("state", [LedgerState.SENDING, LedgerState.UNRESOLVED])
async def test_cancel_refuses_unclear_placement(state: LedgerState) -> None:
    adapter, info, venue, *_rest = _trading()
    venue_place = venue
    venue_place.reply = _RESTING
    # Seed the ledger through a placement that stays unresolved or in flight.
    if state is LedgerState.UNRESOLVED:
        venue.error = UnknownOutcome("hyperliquid exchange outcome is unknown")
        with pytest.raises(UnknownOutcome):
            await adapter.place_order(_session(), _intent())
        venue.error = None
        venue.reply = _CANCEL_OK
        before = len(venue.calls)
        info_before = len(info.calls)
        with pytest.raises(UnknownOutcome):
            await adapter.cancel_order(_session(), _btc(), _CLIENT_ID)
        assert len(venue.calls) == before
        assert len(info.calls) == info_before
        return
    venue.release.clear()
    placing = asyncio.create_task(adapter.place_order(_session(), _intent()))
    await venue.started.wait()
    with pytest.raises(UnknownOutcome):
        await adapter.cancel_order(_session(), _btc(), _CLIENT_ID)
    venue.release.set()
    await placing
    cancel_sends = [
        call
        for call in venue.calls
        if isinstance(call[0], dict) and call[0].get("type") == "cancelByCloid"
    ]
    assert cancel_sends == []


@pytest.mark.parametrize("state", [LedgerState.PLACED, LedgerState.REJECTED, LedgerState.NOT_SENT])
async def test_cancel_proceeds_for_finished_or_absent_entries(state: LedgerState) -> None:
    adapter, info, venue, *_rest = _trading()
    if state is LedgerState.PLACED:
        venue.reply = _RESTING
        await adapter.place_order(_session(), _intent())
    elif state is LedgerState.REJECTED:
        venue.error = ExchangeRejected("rejected", "hyperliquid", "err")
        with pytest.raises(ExchangeRejected):
            await adapter.place_order(_session(), _intent())
        venue.error = None
    else:
        venue.error = ExchangeDown("hyperliquid exchange is unavailable")
        with pytest.raises(ExchangeDown):
            await adapter.place_order(_session(), _intent())
        venue.error = None
    venue.reply = _CANCEL_OK
    info.order_status["0x" + _CLIENT_ID] = _status(_OPEN, "canceled", "0.00039")
    before = len(venue.calls)
    order = await adapter.cancel_order(_session(), _btc(), _CLIENT_ID)
    assert order.status is OrderStatus.CANCELLED
    assert len(venue.calls) == before + 1


async def test_cancel_of_an_absent_id_proceeds() -> None:
    adapter, info, venue, *_rest = _trading()
    info.order_status["0x" + _CLIENT_ID] = _status(_OPEN, "canceled", "0.00039")
    order = await adapter.cancel_order(_session(), _btc(), _CLIENT_ID)
    assert order.status is OrderStatus.CANCELLED
    assert len(venue.calls) == 1


async def test_delisted_coin_stays_cancellable() -> None:
    adapter, info, venue, *_rest = _trading()
    info.order_status["0x" + _CLIENT_ID] = _status(_OPEN, "canceled", "0.00039")
    # The lookup still requires the venue coin to match the requested instrument.
    found = _status(_OPEN, "canceled", "0.1")
    order_body = found["order"]
    assert isinstance(order_body, dict)
    inner = order_body["order"]
    assert isinstance(inner, dict)
    inner["coin"] = "MATIC"
    inner["origSz"] = "0.1"
    info.order_status["0x" + _CLIENT_ID] = found
    order = await adapter.cancel_order(_session(), _matic(), _CLIENT_ID)
    assert order.status is OrderStatus.CANCELLED
    action = venue.calls[0][0]
    assert isinstance(action, dict)
    cancels = action["cancels"]
    assert isinstance(cancels, list)
    item = cancels[0]
    assert isinstance(item, dict)
    assert item["asset"] == 5


async def test_cancelled_caller_does_not_cancel_the_send() -> None:
    adapter, info, venue, *_rest = _trading()
    info.order_status["0x" + _CLIENT_ID] = _status(_OPEN, "canceled", "0.00039")
    venue.release.clear()
    caller = asyncio.create_task(adapter.cancel_order(_session(), _btc(), _CLIENT_ID))
    await venue.started.wait()
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    venue.release.set()
    pending = list(adapter._cancel_tasks)
    if pending:
        await pending[0]
    await asyncio.sleep(0)
    assert len(venue.calls) == 1
    assert adapter._cancel_tasks == set()


async def test_successful_cancel_updates_placed_ledger_for_repeat_place() -> None:
    adapter, info, venue, *_rest = _trading()
    venue.reply = _RESTING
    placed = await adapter.place_order(_session(), _intent())
    assert placed.status is OrderStatus.OPEN
    venue.reply = _CANCEL_OK
    info.order_status["0x" + _CLIENT_ID] = _status(_OPEN, "canceled", "0.00039")
    cancelled = await adapter.cancel_order(_session(), _btc(), _CLIENT_ID)
    entry = adapter._ledger.get("acct-1", _CLIENT_ID)
    assert entry is not None
    assert entry.state is LedgerState.PLACED
    assert entry.order is not None
    assert entry.order.status is OrderStatus.CANCELLED
    assert cancelled.status is OrderStatus.CANCELLED
    info_before = len(info.calls)
    sends_before = len(venue.calls)
    again = await adapter.place_order(_session(), _intent())
    assert again.status is OrderStatus.CANCELLED
    assert again.client_order_id == _CLIENT_ID
    assert len(info.calls) == info_before
    assert len(venue.calls) == sends_before


@pytest.mark.parametrize("state", [LedgerState.REJECTED, LedgerState.NOT_SENT])
async def test_cancel_leaves_non_placed_ledger_entries_untouched(state: LedgerState) -> None:
    adapter, info, venue, *_rest = _trading()
    if state is LedgerState.REJECTED:
        venue.error = ExchangeRejected("rejected", "hyperliquid", "err")
        with pytest.raises(ExchangeRejected):
            await adapter.place_order(_session(), _intent())
        venue.error = None
    else:
        venue.error = ExchangeDown("hyperliquid exchange is unavailable")
        with pytest.raises(ExchangeDown):
            await adapter.place_order(_session(), _intent())
        venue.error = None
    before = adapter._ledger.get("acct-1", _CLIENT_ID)
    assert before is not None
    assert before.state is state
    before_order = before.order
    venue.reply = _CANCEL_OK
    info.order_status["0x" + _CLIENT_ID] = _status(_OPEN, "canceled", "0.00039")
    await adapter.cancel_order(_session(), _btc(), _CLIENT_ID)
    after = adapter._ledger.get("acct-1", _CLIENT_ID)
    assert after is not None
    assert after.state is state
    assert after.order is before_order


async def test_cancelled_caller_still_updates_the_placed_ledger() -> None:
    adapter, info, venue, *_rest = _trading()
    venue.reply = _RESTING
    await adapter.place_order(_session(), _intent())
    venue.reply = _CANCEL_OK
    info.order_status["0x" + _CLIENT_ID] = _status(_OPEN, "canceled", "0.00039")
    venue.started.clear()
    venue.release.clear()
    caller = asyncio.create_task(adapter.cancel_order(_session(), _btc(), _CLIENT_ID))
    await venue.started.wait()
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    venue.release.set()
    pending = list(adapter._cancel_tasks)
    if pending:
        await pending[0]
    await asyncio.sleep(0)
    entry = adapter._ledger.get("acct-1", _CLIENT_ID)
    assert entry is not None
    assert entry.state is LedgerState.PLACED
    assert entry.order is not None
    assert entry.order.status is OrderStatus.CANCELLED


async def test_concurrent_cancels_each_send_once() -> None:
    adapter, info, venue, *_rest = _trading()
    info.order_status["0x" + _CLIENT_ID] = _status(_OPEN, "canceled", "0.00039")
    first = asyncio.create_task(adapter.cancel_order(_session(), _btc(), _CLIENT_ID))
    second = asyncio.create_task(adapter.cancel_order(_session(), _btc(), _CLIENT_ID))
    orders = await asyncio.gather(first, second)
    assert orders[0].status is OrderStatus.CANCELLED
    assert orders[1].status is OrderStatus.CANCELLED
    assert len(venue.calls) == 2


async def test_validate_credentials_ok_and_warning_and_failures() -> None:
    adapter, info, _venue, *_rest = _trading()
    info.extra_agents = _agents(_CLOCK + timedelta(days=30))
    ok = await adapter.validate_credentials(_session())
    assert ok.ok is True
    assert ok.withdrawal_permission_detected is None
    assert ok.permissions == ["trade"]
    assert ok.external_account_ref == _MASTER
    _assert_safe(ok)
    assert any(name == "extraAgents" for name, _params in info.calls)

    info.extra_agents = _agents(_CLOCK + timedelta(days=10))
    warn = await adapter.validate_credentials(_session())
    assert warn.ok is True
    assert "10 days" in warn.message
    assert "renew" in warn.message
    _assert_safe(warn)

    info.extra_agents = _agents(_CLOCK + timedelta(days=30), address="0x" + "22" * 20)
    missing = await adapter.validate_credentials(_session())
    assert missing.ok is False
    _assert_safe(missing)

    info.extra_agents = _agents(_CLOCK - timedelta(days=1))
    expired = await adapter.validate_credentials(_session())
    assert expired.ok is False
    _assert_safe(expired)

    bad = await adapter.validate_credentials(_session(secret="not-a-key"))
    assert bad.ok is False
    _assert_safe(bad)

    other, other_info, *_rest = _trading()
    other_info.abstraction = "portfolio"
    other_info.extra_agents = _agents(_CLOCK + timedelta(days=30))
    mode = await other.validate_credentials(_session())
    assert mode.ok is False
    _assert_safe(mode)


async def test_unknown_instrument_loads_meta_once() -> None:
    adapter, info, venue, *_rest = _trading()
    unknown = _btc().model_copy(update={"canonical_symbol": "NOPE", "venue_symbol": "NOPE"})
    with pytest.raises(ValidationFailed, match="unknown"):
        await adapter.place_order(
            _session(),
            _intent().model_copy(update={"instrument": unknown}),
        )
    assert sum(1 for name, _params in info.calls if name == "meta") == 1
    assert venue.calls == []


async def test_read_only_cancel_and_validate_stay_unsupported() -> None:
    adapter = HyperliquidAdapter(HyperliquidNetwork.TESTNET, _MASTER, FixtureInfo(), _utc)
    with pytest.raises(NotSupported):
        await adapter.cancel_order(_session(), _btc(), _CLIENT_ID)
    with pytest.raises(NotSupported):
        await adapter.validate_credentials(_session())
    assert adapter.capabilities.read_only is True


def test_trading_cancel_and_validate_weights() -> None:
    adapter, *_rest = _trading()
    weights = adapter.rate_limits.default_request_weights
    assert weights["cancel_order"] == (
        1 + info_weight("meta") + info_weight("userAbstraction") + info_weight("orderStatus")
    )
    assert weights["cancel_order"] == 43
    assert weights["validate_credentials"] == (
        info_weight("userAbstraction") + info_weight("extraAgents")
    )
    assert adapter.capabilities.supports_cancel_all is False
