"""Live testnet findings of 2026-12-19. Offline stand-ins only. No network."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from pydantic import SecretStr
from tests.exchanges.hyperliquid.fixture_info import FixtureInfo, load_json

from pluri_api.domain.enums import (
    ExchangeEnvironment,
    OrderSide,
    OrderType,
    TimeInForce,
)
from pluri_api.domain.errors import (
    AuthFailed,
    ExchangeRejected,
    InsufficientMargin,
    ValidationFailed,
)
from pluri_api.domain.models import Instrument, OrderIntent
from pluri_api.exchanges.hyperliquid.adapter import AGENT_SECRET_NAME, HyperliquidAdapter
from pluri_api.exchanges.hyperliquid.info_client import HyperliquidNetwork
from pluri_api.exchanges.hyperliquid.instruments import parse_universe
from pluri_api.exchanges.hyperliquid.ledger import LedgerState
from pluri_api.exchanges.hyperliquid.nonce import NonceManager
from pluri_api.exchanges.session import AdapterSession

_MASTER = "0x" + "11" * 20
_KEY = "0x" + ("cd" * 32)
_CLIENT_ID = "69582900fc6a094d9552f0a70876c722"
_NOW = 1_700_000_000_000
_LIVE_MARGIN = "Insufficient margin to place order. asset=3"
_LIVE_AUTH = "User or API Wallet 0x" + ("ab" * 20) + " does not exist."
_ADDRESS = "0x" + ("ab" * 20)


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
        self.calls = 0
        self.reply: object = None
        self.error: Exception | None = None

    async def post_action(
        self,
        action: object,
        nonce: int,
        signature: object,
        expires_after: int | None = None,
    ) -> dict[str, object]:
        del action, nonce, signature, expires_after
        self.calls += 1
        if self.error is not None:
            raise self.error
        if not isinstance(self.reply, dict):
            raise RuntimeError("stand-in reply is not an object")
        return self.reply


def _utc() -> datetime:
    return datetime(2026, 12, 19, tzinfo=UTC)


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
        quantity=Decimal("0.001"),
        limit_price=Decimal("30000"),
        time_in_force=TimeInForce.GTC,
        reduce_only=False,
    )


def _market() -> OrderIntent:
    return OrderIntent(
        client_order_id=_CLIENT_ID,
        instrument=_btc(),
        order_side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        quantity=Decimal("0.001"),
        limit_price=None,
        time_in_force=TimeInForce.IOC,
        reduce_only=False,
        max_slippage_bps=100,
    )


def _trading() -> tuple[HyperliquidAdapter, _Exchange]:
    clock = _MsClock()
    venue = _Exchange()
    adapter = HyperliquidAdapter(
        HyperliquidNetwork.TESTNET,
        _MASTER,
        FixtureInfo(),
        _utc,
        exchange_client=venue,
        nonce_manager=NonceManager(clock),
        skew_guard=_Guard(),
        ms_clock=clock,
    )
    return adapter, venue


def _per_order_error(text: str) -> dict[str, object]:
    return {
        "status": "ok",
        "response": {"type": "order", "data": {"statuses": [{"error": text}]}},
    }


async def _assert_rejected_and_reuse_refused(
    adapter: HyperliquidAdapter,
    venue: _Exchange,
    intent: OrderIntent,
    expected: type[Exception],
) -> Exception:
    with pytest.raises(expected) as caught:
        await adapter.place_order(_session(), intent)
    entry = adapter._ledger.get("acct-1", _CLIENT_ID)
    assert entry is not None
    assert entry.state is LedgerState.REJECTED
    with pytest.raises(ValidationFailed, match="already used"):
        await adapter.place_order(_session(), intent)
    assert venue.calls == 1
    return caught.value


@pytest.mark.parametrize(
    "text",
    [
        _LIVE_MARGIN,
        "Insufficient margin to place order. asset=7",
        "INSUFFICIENT MARGIN to place order. asset=3",
    ],
)
async def test_margin_text_maps_to_insufficient_margin(text: str) -> None:
    adapter, venue = _trading()
    venue.reply = _per_order_error(text)
    error = await _assert_rejected_and_reuse_refused(
        adapter, venue, _limit(), InsufficientMargin
    )
    assert error.message == "hyperliquid margin is not enough"
    assert _ADDRESS not in error.message
    assert _KEY not in error.message


@pytest.mark.parametrize(
    "text",
    [
        _LIVE_AUTH,
        "User or API Wallet 0x" + ("cd" * 20) + " does not exist.",
        "user or api wallet 0x" + ("ab" * 20) + " DOES NOT EXIST.",
    ],
)
async def test_auth_text_maps_to_auth_failed_without_address(text: str) -> None:
    adapter, venue = _trading()
    venue.error = ExchangeRejected(text, "hyperliquid", "err")
    error = await _assert_rejected_and_reuse_refused(adapter, venue, _limit(), AuthFailed)
    visible = " ".join([error.message, str(error), repr(error)])
    assert error.message == "hyperliquid signing wallet is not an approved agent"
    assert _ADDRESS not in visible
    assert "0x" + ("cd" * 20) not in visible
    assert _KEY not in visible
    assert not hasattr(error, "exchange_text")


async def test_unrelated_rejection_stays_exchange_rejected() -> None:
    adapter, venue = _trading()
    venue.reply = _per_order_error("Order must have minimum value of $10. asset=3")
    error = await _assert_rejected_and_reuse_refused(
        adapter, venue, _limit(), ExchangeRejected
    )
    assert isinstance(error, ExchangeRejected)
    assert "asset=3" in error.exchange_text


async def test_plain_rejection_redacts_hex_addresses() -> None:
    adapter, venue = _trading()
    venue.reply = _per_order_error(f"rejected for {_ADDRESS} asset=3")
    error = await _assert_rejected_and_reuse_refused(
        adapter, venue, _limit(), ExchangeRejected
    )
    assert isinstance(error, ExchangeRejected)
    assert _ADDRESS not in error.message
    assert _ADDRESS not in error.exchange_text
    assert "0x<redacted>" in error.exchange_text


async def test_top_level_err_keeps_exchange_text_err() -> None:
    adapter, venue = _trading()
    venue.error = ExchangeRejected(
        f"Order was rejected for {_ADDRESS}",
        "hyperliquid",
        "err",
    )
    error = await _assert_rejected_and_reuse_refused(
        adapter, venue, _limit(), ExchangeRejected
    )
    assert isinstance(error, ExchangeRejected)
    assert error.exchange_code == "hyperliquid"
    assert error.exchange_text == "err"
    assert _ADDRESS not in error.message
    assert _ADDRESS not in error.exchange_text
    assert "0x<redacted>" in error.message


async def test_http_4xx_rejection_keeps_exchange_text_400() -> None:
    adapter, venue = _trading()
    venue.error = ExchangeRejected(
        "hyperliquid exchange request was rejected",
        "hyperliquid",
        "400",
    )
    error = await _assert_rejected_and_reuse_refused(
        adapter, venue, _limit(), ExchangeRejected
    )
    assert isinstance(error, ExchangeRejected)
    assert error.exchange_code == "hyperliquid"
    assert error.exchange_text == "400"
    assert error.message == "hyperliquid exchange request was rejected"
    assert _ADDRESS not in error.message
    assert _ADDRESS not in error.exchange_text


async def test_unmapped_per_order_error_keeps_redacted_text() -> None:
    adapter, venue = _trading()
    venue.reply = _per_order_error(f"Order must have minimum value of $10. {_ADDRESS} asset=3")
    error = await _assert_rejected_and_reuse_refused(
        adapter, venue, _limit(), ExchangeRejected
    )
    assert isinstance(error, ExchangeRejected)
    assert error.exchange_code == "hyperliquid"
    assert _ADDRESS not in error.message
    assert _ADDRESS not in error.exchange_text
    assert "0x<redacted>" in error.exchange_text
    assert "asset=3" in error.exchange_text
    assert error.exchange_text != "err"


async def test_market_margin_and_auth_texts_map_the_same_way() -> None:
    adapter, venue = _trading()
    venue.reply = _per_order_error(_LIVE_MARGIN)
    await _assert_rejected_and_reuse_refused(adapter, venue, _market(), InsufficientMargin)

    adapter, venue = _trading()
    venue.error = ExchangeRejected(_LIVE_AUTH, "hyperliquid", "err")
    error = await _assert_rejected_and_reuse_refused(adapter, venue, _market(), AuthFailed)
    assert _ADDRESS not in error.message
    assert _KEY not in error.message
