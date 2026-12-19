"""Offline Hyperliquid limit placement. Fake clients and a fake clock. No network."""

from __future__ import annotations

import asyncio
import inspect
import json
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
from pluri_api.exchanges.hyperliquid.info_client import HyperliquidNetwork
from pluri_api.exchanges.hyperliquid.instruments import parse_universe
from pluri_api.exchanges.hyperliquid.ledger import LedgerState, PlacementLedger
from pluri_api.exchanges.hyperliquid.nonce import NonceManager
from pluri_api.exchanges.session import AdapterSession

_MASTER = "0x" + "11" * 20
_KEY = "0x" + ("cd" * 32)
_CLIENT_ID = "69582900fc6a094d9552f0a70876c722"
_NOW = 1_700_000_000_000
_RESTING = load_json("exchange_replies/A_place.json")
_MIN_ERROR = load_json("exchange_replies/B_place.json")
_ALO_ERROR = load_json("exchange_replies/C_place.json")
_EXPIRED = load_json("expiry_replies/A_stale.json")
_CLOID_STATUS = load_json("exchange_replies/A_orderStatus_cloid.json")
_UNKNOWN = load_json("testnet_account/orderStatus_unknown_oid.json")


class _MsClock:
    def __init__(self, now: int = _NOW) -> None:
        self.now = now

    def __call__(self) -> int:
        return self.now


class _Guard:
    def __init__(self) -> None:
        self.calls = 0
        self.error: Exception | None = None

    async def ensure_within_limit(self) -> None:
        self.calls += 1
        if self.error is not None:
            raise self.error


class _Exchange:
    def __init__(self) -> None:
        self.calls: list[tuple[object, int, object, int | None]] = []
        self.reply: object = _RESTING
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


def _matic() -> Instrument:
    raw = load_json("testnet/meta.json")
    assert isinstance(raw, dict)
    for item in parse_universe(raw):
        if item.instrument.venue_symbol == "MATIC":
            return item.instrument
    raise AssertionError("MATIC is missing from the recorded universe")


def _intent(**overrides: object) -> OrderIntent:
    payload: dict[str, object] = {
        "client_order_id": _CLIENT_ID,
        "instrument": _btc(),
        "order_side": OrderSide.BUY,
        "order_type": OrderType.LIMIT,
        "quantity": Decimal("0.001"),
        "limit_price": Decimal("30000"),
        "time_in_force": TimeInForce.GTC,
        "reduce_only": False,
    }
    payload.update(overrides)
    return OrderIntent.model_validate(payload)


def _session(
    *,
    account_ref: str = "acct-1",
    environment: ExchangeEnvironment = ExchangeEnvironment.TESTNET,
    exchange_code: str = "hyperliquid",
    secret: str | None = _KEY,
) -> AdapterSession:
    secrets = {} if secret is None else {AGENT_SECRET_NAME: SecretStr(secret)}
    return AdapterSession(
        account_ref=account_ref,
        exchange_code=exchange_code,
        environment=environment,
        secrets=secrets,
    )


def _trading(
    info: FixtureInfo | None = None,
    exchange: _Exchange | None = None,
    guard: _Guard | None = None,
    clock: _MsClock | None = None,
    nonces: NonceManager | None = None,
) -> tuple[HyperliquidAdapter, FixtureInfo, _Exchange, _Guard, _MsClock, NonceManager]:
    client = info or FixtureInfo()
    venue = exchange or _Exchange()
    skew = guard or _Guard()
    ms = clock or _MsClock()
    manager = nonces or NonceManager(ms)
    adapter = HyperliquidAdapter(
        HyperliquidNetwork.TESTNET,
        _MASTER,
        client,
        _utc,
        exchange_client=venue,
        nonce_manager=manager,
        skew_guard=skew,
        ms_clock=ms,
    )
    return adapter, client, venue, skew, ms, manager


def _read_only() -> HyperliquidAdapter:
    return HyperliquidAdapter(HyperliquidNetwork.TESTNET, _MASTER, FixtureInfo(), _utc)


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
                            "avgPx": "30000",
                            "cloid": "0x" + _CLIENT_ID,
                        }
                    }
                ]
            },
        },
    }


def _fail_info(info: FixtureInfo) -> None:
    info.fail_error = ExchangeDown("hyperliquid is unavailable")
    for request_type in (
        "meta",
        "allMids",
        "userAbstraction",
        "spotClearinghouseState",
        "clearinghouseState",
        "frontendOpenOrders",
        "orderStatus",
        "userFillsByTime",
        "userFunding",
    ):
        info.fail_after[request_type] = 0


def _echo_cloid(reply: dict[str, object], action: object) -> dict[str, object]:
    """Stand-in: echo the client id that was sent. This is not a recorded reply."""
    copied = json.loads(json.dumps(reply))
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
    if isinstance(body, dict) and "cloid" in body:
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


def test_read_only_construction_is_unchanged() -> None:
    adapter = _read_only()
    names = [name.lower() for name in inspect.signature(HyperliquidAdapter.__init__).parameters]
    for name in names:
        assert "key" not in name
        assert "secret" not in name
        assert "private" not in name
    for name in vars(adapter):
        lowered = name.lower()
        assert "key" not in lowered
        assert "secret" not in lowered
        assert "private" not in lowered
    assert adapter.capabilities.read_only is True
    assert adapter.capabilities.supports_client_order_id is False
    assert adapter.capabilities.supported_order_types == {OrderType.LIMIT, OrderType.MARKET}


def test_trading_capabilities_include_limit_and_market() -> None:
    adapter, *_rest = _trading()
    caps = adapter.capabilities
    assert caps.read_only is False
    assert caps.supports_client_order_id is True
    assert caps.supports_order_lookup_by_client_id is True
    assert caps.supports_reduce_only is True
    assert caps.supports_post_only is True
    assert caps.supported_order_types == {OrderType.LIMIT, OrderType.MARKET}
    assert caps.supported_time_in_force == {TimeInForce.GTC, TimeInForce.IOC, TimeInForce.ALO}
    assert caps.tp_sl_style.value == "NONE"
    assert caps.supports_close_position is False
    assert caps.supports_cancel_all is False
    assert caps.supports_set_leverage is True
    assert caps.supports_tp_sl is False
    assert caps.supports_private_stream is False
    assert str(caps.matrix_reviewed_on) == "2026-12-18"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"exchange_client": _Exchange()},
        {"nonce_manager": NonceManager(_MsClock())},
        {"skew_guard": _Guard()},
        {"exchange_client": _Exchange(), "nonce_manager": NonceManager(_MsClock())},
    ],
)
def test_partial_trading_dependencies_are_refused(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValidationFailed, match="together"):
        HyperliquidAdapter(
            HyperliquidNetwork.TESTNET,
            _MASTER,
            FixtureInfo(),
            _utc,
            **kwargs,  # type: ignore[arg-type]
        )


def test_mainnet_trading_dependencies_are_refused() -> None:
    with pytest.raises(ValidationFailed, match="testnet only"):
        HyperliquidAdapter(
            HyperliquidNetwork.MAINNET,
            _MASTER,
            FixtureInfo(),
            _utc,
            exchange_client=_Exchange(),
            nonce_manager=NonceManager(_MsClock()),
            skew_guard=_Guard(),
        )


@pytest.mark.parametrize(
    "overrides",
    [
        {"take_profit": Decimal("31000")},
        {"stop_loss": Decimal("29000")},
        {"client_order_id": "not-a-cloid"},
        {"client_order_id": "AB" * 16},
        {"limit_price": Decimal("30000.1")},
        {"quantity": Decimal("0.000001")},
        {"instrument": _matic()},
    ],
)
async def test_validation_matrix_sends_nothing(overrides: dict[str, object]) -> None:
    adapter, _info, venue, _guard, _clock, _nonces = _trading()
    with pytest.raises(ValidationFailed):
        await adapter.place_order(_session(), _intent(**overrides))
    assert venue.calls == []
    assert adapter._ledger.get("acct-1", str(overrides.get("client_order_id", _CLIENT_ID))) is None


async def test_wrong_exchange_and_live_session_send_nothing() -> None:
    adapter, _info, venue, *_rest = _trading()
    with pytest.raises(ValidationFailed):
        await adapter.place_order(_session(exchange_code="fake"), _intent())
    with pytest.raises(ValidationFailed):
        await adapter.place_order(_session(environment=ExchangeEnvironment.LIVE), _intent())
    other = _btc().model_copy(update={"exchange_code": "fake"})
    with pytest.raises(ValidationFailed):
        await adapter.place_order(_session(), _intent(instrument=other))
    assert venue.calls == []
    assert len(adapter._ledger) == 0


async def test_unknown_instrument_sends_nothing() -> None:
    adapter, _info, venue, *_rest = _trading()
    unknown = _btc().model_copy(update={"canonical_symbol": "NOPE", "venue_symbol": "NOPE"})
    with pytest.raises(ValidationFailed, match="unknown"):
        await adapter.place_order(_session(), _intent(instrument=unknown))
    assert venue.calls == []
    assert len(adapter._ledger) == 0


async def test_read_only_place_order_is_not_supported() -> None:
    adapter = _read_only()
    with pytest.raises(NotSupported) as caught:
        await adapter.place_order(_session(), _intent())
    assert caught.value.operation == "place_order"


async def test_resting_placement_sends_once_and_records_the_order() -> None:
    adapter, info, venue, guard, clock, _nonces = _trading()
    info.order_status["0x" + _CLIENT_ID] = _CLOID_STATUS
    order = await adapter.place_order(_session(), _intent())
    assert order.status is OrderStatus.OPEN
    assert order.filled_quantity == Decimal("0")
    assert order.raw_status == "resting"
    assert order.client_order_id == _CLIENT_ID
    assert len(venue.calls) == 1
    assert venue.calls[0][3] == clock.now + 8000
    assert guard.calls == 1
    action = venue.calls[0][0]
    assert isinstance(action, dict)
    orders = action["orders"]
    assert isinstance(orders, list)
    wire = orders[0]
    assert isinstance(wire, dict)
    assert wire["a"] == 3
    assert wire["c"] == "0x" + _CLIENT_ID
    again = await adapter.place_order(_session(), _intent())
    assert again == order
    assert len(venue.calls) == 1
    _assert_no_key(order)
    _assert_no_key(adapter)


async def test_filled_placement_uses_reply_size_and_price() -> None:
    adapter, _info, venue, *_rest = _trading()
    venue.reply = _filled_reply()
    order = await adapter.place_order(_session(), _intent())
    assert order.status is OrderStatus.FILLED
    assert order.quantity == Decimal("0.001")
    assert order.filled_quantity == Decimal("0.001")
    assert order.average_price == Decimal("30000")
    assert order.raw_status == "filled"
    assert len(venue.calls) == 1


@pytest.mark.parametrize("reply", [_MIN_ERROR, _ALO_ERROR])
async def test_per_order_error_is_rejected_and_never_retried(reply: object) -> None:
    adapter, _info, venue, *_rest = _trading()
    venue.reply = reply
    with pytest.raises(ExchangeRejected) as caught:
        await adapter.place_order(_session(), _intent())
    assert "asset=" in caught.value.exchange_text
    assert len(venue.calls) == 1
    entry = adapter._ledger.get("acct-1", _CLIENT_ID)
    assert entry is not None
    assert entry.state is LedgerState.REJECTED
    with pytest.raises(ValidationFailed, match="already used"):
        await adapter.place_order(_session(), _intent())
    assert len(venue.calls) == 1


async def test_expired_action_is_rejected_and_the_order_is_absent() -> None:
    adapter, _info, venue, *_rest = _trading()
    expired = _EXPIRED
    assert isinstance(expired, dict)
    venue.error = ExchangeRejected(str(expired["response"]), "hyperliquid", "err")
    with pytest.raises(ExchangeRejected, match="Action already expired"):
        await adapter.place_order(_session(), _intent())
    assert len(venue.calls) == 1
    entry = adapter._ledger.get("acct-1", _CLIENT_ID)
    assert entry is not None
    assert entry.state is LedgerState.REJECTED


async def test_connect_failure_is_not_sent_and_is_not_retried() -> None:
    adapter, _info, venue, *_rest = _trading()
    venue.error = ExchangeDown("hyperliquid exchange is unavailable")
    with pytest.raises(ExchangeDown):
        await adapter.place_order(_session(), _intent())
    assert len(venue.calls) == 1
    entry = adapter._ledger.get("acct-1", _CLIENT_ID)
    assert entry is not None
    assert entry.state is LedgerState.NOT_SENT
    with pytest.raises(ValidationFailed, match="already used"):
        await adapter.place_order(_session(), _intent())
    assert len(venue.calls) == 1


async def test_skew_guard_failure_sends_nothing_and_leaves_not_sent() -> None:
    adapter, _info, venue, guard, *_rest = _trading()
    guard.error = ExchangeDown("exchange clock could not be measured")
    with pytest.raises(ExchangeDown):
        await adapter.place_order(_session(), _intent())
    assert venue.calls == []
    entry = adapter._ledger.get("acct-1", _CLIENT_ID)
    assert entry is not None
    assert entry.state is LedgerState.NOT_SENT


@pytest.mark.parametrize(
    "error",
    [
        UnknownOutcome("hyperliquid exchange outcome is unknown"),
        RateLimited("hyperliquid exchange rate limit was hit"),
        RuntimeError("stand-in failure"),
    ],
)
async def test_unclear_failures_are_unresolved_and_never_retried(error: Exception) -> None:
    adapter, _info, venue, _guard, clock, _nonces = _trading()
    venue.error = error
    expected = RateLimited if isinstance(error, RateLimited) else UnknownOutcome
    with pytest.raises(expected) as caught:
        await adapter.place_order(_session(), _intent())
    if isinstance(caught.value, UnknownOutcome):
        assert caught.value.conclusive_after_ms == clock.now + 8000 + 10000
    assert len(venue.calls) == 1
    entry = adapter._ledger.get("acct-1", _CLIENT_ID)
    assert entry is not None
    assert entry.state is LedgerState.UNRESOLVED
    with pytest.raises(UnknownOutcome):
        await adapter.place_order(_session(), _intent())
    assert len(venue.calls) == 1


async def test_waiting_reply_is_unresolved() -> None:
    adapter, _info, venue, *_rest = _trading()
    venue.reply = {
        "status": "ok",
        "response": {"type": "order", "data": {"statuses": ["waitingForFill"]}},
    }
    with pytest.raises(UnknownOutcome):
        await adapter.place_order(_session(), _intent())
    entry = adapter._ledger.get("acct-1", _CLIENT_ID)
    assert entry is not None
    assert entry.state is LedgerState.UNRESOLVED
    assert len(venue.calls) == 1


async def test_same_id_different_fingerprint_is_refused() -> None:
    adapter, _info, venue, *_rest = _trading()
    await adapter.place_order(_session(), _intent())
    with pytest.raises(ValidationFailed, match="different parameters"):
        await adapter.place_order(_session(), _intent(quantity=Decimal("0.002")))
    assert len(venue.calls) == 1


async def test_nonce_increases_across_placements() -> None:
    adapter, _info, venue, *_rest = _trading()
    await adapter.place_order(_session(), _intent(client_order_id="11" * 16))
    await adapter.place_order(_session(), _intent(client_order_id="22" * 16))
    assert venue.calls[1][1] > venue.calls[0][1]


async def test_unresolved_lookup_found_absent_and_failure() -> None:
    adapter, info, venue, _guard, clock, _nonces = _trading()
    venue.error = UnknownOutcome("hyperliquid exchange outcome is unknown")
    with pytest.raises(UnknownOutcome) as caught:
        await adapter.place_order(_session(), _intent())
    conclusive = caught.value.conclusive_after_ms
    assert conclusive == clock.now + 18000
    clock.now = conclusive - 1
    with pytest.raises(UnknownOutcome) as early:
        await adapter.place_order(_session(), _intent())
    assert early.value.conclusive_after_ms == conclusive
    assert len(venue.calls) == 1
    clock.now = conclusive
    info.order_status["0x" + _CLIENT_ID] = _CLOID_STATUS
    found = await adapter.place_order(_session(), _intent())
    assert found.client_order_id == _CLIENT_ID
    assert len(venue.calls) == 1

    adapter2, info2, venue2, _guard2, clock2, _nonces2 = _trading()
    venue2.error = UnknownOutcome("hyperliquid exchange outcome is unknown")
    with pytest.raises(UnknownOutcome):
        await adapter2.place_order(_session(), _intent(client_order_id="33" * 16))
    clock2.now = clock2.now + 18000
    info2.order_status["0x" + "33" * 16] = _UNKNOWN
    with pytest.raises(ValidationFailed, match="never found"):
        await adapter2.place_order(_session(), _intent(client_order_id="33" * 16))
    assert len(venue2.calls) == 1

    adapter3, info3, venue3, _guard3, clock3, _nonces3 = _trading()
    venue3.error = UnknownOutcome("hyperliquid exchange outcome is unknown")
    with pytest.raises(UnknownOutcome):
        await adapter3.place_order(_session(), _intent(client_order_id="44" * 16))
    clock3.now = clock3.now + 18000
    info3.fail_after["orderStatus"] = 0
    info3.fail_error = ExchangeDown("hyperliquid is unavailable")
    with pytest.raises(ExchangeDown):
        await adapter3.place_order(_session(), _intent(client_order_id="44" * 16))
    entry = adapter3._ledger.get("acct-1", "44" * 16)
    assert entry is not None
    assert entry.state is LedgerState.UNRESOLVED


async def test_concurrent_same_id_sends_once() -> None:
    adapter, _info, venue, *_rest = _trading()
    venue.release.clear()
    first = asyncio.create_task(adapter.place_order(_session(), _intent()))
    await venue.started.wait()
    second = asyncio.create_task(adapter.place_order(_session(), _intent()))
    await asyncio.sleep(0)
    venue.release.set()
    orders = await asyncio.gather(first, second)
    assert orders[0] == orders[1]
    assert len(venue.calls) == 1


async def test_cancelling_one_caller_does_not_cancel_the_send() -> None:
    adapter, _info, venue, *_rest = _trading()
    venue.release.clear()
    first = asyncio.create_task(adapter.place_order(_session(), _intent()))
    await venue.started.wait()
    second = asyncio.create_task(adapter.place_order(_session(), _intent()))
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    venue.release.set()
    order = await second
    assert order.raw_status == "resting"
    assert len(venue.calls) == 1
    entry = adapter._ledger.get("acct-1", _CLIENT_ID)
    assert entry is not None
    assert entry.state is LedgerState.PLACED


async def test_cancelling_all_callers_never_leaves_sending() -> None:
    adapter, _info, venue, *_rest = _trading()
    venue.release.clear()
    first = asyncio.create_task(adapter.place_order(_session(), _intent()))
    await venue.started.wait()
    second = asyncio.create_task(adapter.place_order(_session(), _intent()))
    await asyncio.sleep(0)
    first.cancel()
    second.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    with pytest.raises(asyncio.CancelledError):
        await second
    venue.release.set()
    inflight = adapter._inflight.get(("acct-1", _CLIENT_ID))
    if inflight is not None:
        await inflight
    await asyncio.sleep(0)
    entry = adapter._ledger.get("acct-1", _CLIENT_ID)
    assert entry is not None
    assert entry.state is not LedgerState.SENDING
    assert entry.state in {LedgerState.PLACED, LedgerState.UNRESOLVED}


async def test_lookup_by_client_id_uses_the_cloid_and_unknown_is_none() -> None:
    adapter, info, venue, *_rest = _trading()
    info.order_status["0x" + _CLIENT_ID] = _CLOID_STATUS
    found = await adapter.get_order_by_client_id(_session(), _btc(), _CLIENT_ID)
    assert found is not None
    assert found.client_order_id == _CLIENT_ID
    assert found.exchange_order_id == "67399602798"
    missing = await adapter.get_order_by_client_id(_session(), _btc(), "55" * 16)
    assert missing is None
    assert venue.calls == []
    status_calls = [params for name, params in info.calls if name == "orderStatus"]
    assert status_calls[0]["oid"] == "0x" + _CLIENT_ID


async def test_agent_key_never_appears_in_results_or_errors() -> None:
    adapter, _info, venue, *_rest = _trading()
    session = _session()
    order = await adapter.place_order(session, _intent())
    _assert_no_key(order)
    _assert_no_key(session)
    _assert_no_key(adapter)
    venue.error = ExchangeRejected("rejected", "hyperliquid", "err")
    with pytest.raises(ExchangeRejected) as caught:
        await adapter.place_order(_session(), _intent(client_order_id="66" * 16))
    _assert_no_key(caught.value)
    assert _KEY not in repr(adapter)
    placed = adapter._ledger.get("acct-1", _CLIENT_ID)
    assert placed is not None
    _assert_no_key(placed)
    assert Account.from_key(_KEY).address not in repr(adapter)


def test_ledger_cap_never_evicts_unresolved() -> None:
    ledger = PlacementLedger(cap=2)
    first = ledger.reserve("acct", "aa" * 16, ("BTC", "BUY", "LIMIT", "1", "1", "GTC", False))
    first.state = LedgerState.UNRESOLVED
    second = ledger.reserve("acct", "bb" * 16, ("BTC", "BUY", "LIMIT", "1", "1", "GTC", False))
    second.state = LedgerState.PLACED
    third = ledger.reserve("acct", "cc" * 16, ("BTC", "BUY", "LIMIT", "1", "1", "GTC", False))
    assert ledger.get("acct", "aa" * 16) is first
    assert ledger.get("acct", "bb" * 16) is None
    assert ledger.get("acct", "cc" * 16) is third
    first.state = LedgerState.UNRESOLVED
    third.state = LedgerState.SENDING
    with pytest.raises(ValidationFailed, match="full"):
        ledger.reserve("acct", "dd" * 16, ("BTC", "BUY", "LIMIT", "1", "1", "GTC", False))
    assert ledger.get("acct", "aa" * 16) is first
    assert ledger.get("acct", "cc" * 16) is third


def test_agent_secret_name_matches_existing_settings() -> None:
    assert AGENT_SECRET_NAME == "hl_testnet_agent_private_key"


async def test_repeat_placed_id_answers_from_the_ledger_without_info() -> None:
    adapter, info, venue, *_rest = _trading()
    order = await adapter.place_order(_session(), _intent())
    before = len(info.calls)
    _fail_info(info)
    again = await adapter.place_order(_session(), _intent())
    assert again == order
    assert len(info.calls) == before
    assert len(venue.calls) == 1


async def test_repeat_unresolved_before_deadline_does_not_call_info() -> None:
    adapter, info, venue, *_rest = _trading()
    venue.error = UnknownOutcome("hyperliquid exchange outcome is unknown")
    with pytest.raises(UnknownOutcome):
        await adapter.place_order(_session(), _intent())
    before = len(info.calls)
    _fail_info(info)
    with pytest.raises(UnknownOutcome):
        await adapter.place_order(_session(), _intent())
    assert len(info.calls) == before
    assert len(venue.calls) == 1


@pytest.mark.parametrize(
    "error",
    [
        ExchangeRejected("rejected", "hyperliquid", "err"),
        ExchangeDown("hyperliquid exchange is unavailable"),
    ],
)
async def test_repeat_finished_failure_does_not_call_info(error: Exception) -> None:
    adapter, info, venue, *_rest = _trading()
    venue.error = error
    with pytest.raises(type(error)):
        await adapter.place_order(_session(), _intent())
    before = len(info.calls)
    _fail_info(info)
    with pytest.raises(ValidationFailed, match="already used"):
        await adapter.place_order(_session(), _intent())
    assert len(info.calls) == before
    assert len(venue.calls) == 1


async def test_preflight_failure_creates_no_ledger_entry() -> None:
    adapter, info, venue, *_rest = _trading()
    _fail_info(info)
    with pytest.raises(ExchangeDown):
        await adapter.place_order(_session(), _intent())
    assert adapter._ledger.get("acct-1", _CLIENT_ID) is None
    assert venue.calls == []


async def test_concurrent_first_calls_still_send_once() -> None:
    adapter, _info, venue, *_rest = _trading()
    venue.release.clear()
    first = asyncio.create_task(adapter.place_order(_session(), _intent()))
    await venue.started.wait()
    second = asyncio.create_task(adapter.place_order(_session(), _intent()))
    await asyncio.sleep(0)
    venue.release.set()
    orders = await asyncio.gather(first, second)
    assert orders[0] == orders[1]
    assert len(venue.calls) == 1


async def test_warm_account_cache_skips_user_abstraction() -> None:
    adapter, info, venue, *_rest = _trading()
    await adapter.place_order(_session(), _intent(client_order_id="11" * 16))
    first = sum(1 for name, _params in info.calls if name == "userAbstraction")
    assert first == 1
    await adapter.place_order(_session(), _intent(client_order_id="22" * 16))
    second = sum(1 for name, _params in info.calls if name == "userAbstraction")
    assert second == 1
    assert len(venue.calls) == 2


async def test_partial_filled_reply_is_unknown() -> None:
    adapter, _info, venue, *_rest = _trading()
    venue.reply = _filled_reply("0.0004")
    order = await adapter.place_order(_session(), _intent())
    assert order.status is OrderStatus.UNKNOWN
    assert order.quantity == Decimal("0.001")
    assert order.filled_quantity == Decimal("0.0004")
    assert order.raw_status == "filled_partial"
    assert len(venue.calls) == 1


@pytest.mark.parametrize("total_sz", ["0.002", "0"])
async def test_impossible_filled_size_is_unresolved(total_sz: str) -> None:
    adapter, _info, venue, *_rest = _trading()
    venue.reply = _filled_reply(total_sz)
    with pytest.raises(UnknownOutcome):
        await adapter.place_order(_session(), _intent())
    entry = adapter._ledger.get("acct-1", _CLIENT_ID)
    assert entry is not None
    assert entry.state is LedgerState.UNRESOLVED
    assert len(venue.calls) == 1
    with pytest.raises(UnknownOutcome):
        await adapter.place_order(_session(), _intent())
    assert len(venue.calls) == 1


def test_place_order_weight_matches_cold_cache_calls() -> None:
    from pluri_api.exchanges.hyperliquid.info_client import info_weight

    adapter, *_rest = _trading()
    without_leverage = (
        1 + info_weight("meta") + info_weight("userAbstraction") + info_weight("allMids")
    )
    expected = without_leverage + info_weight("activeAssetData")
    assert without_leverage == 43
    assert expected == 63
    assert adapter.rate_limits.default_request_weights["place_order"] == expected
