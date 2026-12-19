"""Offline Hyperliquid set_leverage and the place_order leverage check. No network."""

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
    MarginMode,
    OrderSide,
    OrderType,
    TimeInForce,
)
from pluri_api.domain.errors import (
    ExchangeDown,
    ExchangeRejected,
    NotSupported,
    UnknownOutcome,
    ValidationFailed,
)
from pluri_api.domain.models import Instrument, OrderIntent
from pluri_api.exchanges.hyperliquid.adapter import AGENT_SECRET_NAME, HyperliquidAdapter
from pluri_api.exchanges.hyperliquid.info_client import HyperliquidNetwork, info_weight
from pluri_api.exchanges.hyperliquid.instruments import parse_universe
from pluri_api.exchanges.hyperliquid.nonce import NonceManager
from pluri_api.exchanges.session import AdapterSession

_MASTER = "0x" + "11" * 20
_KEY = "0x" + ("cd" * 32)
_AGENT = Account.from_key(_KEY).address
_CLIENT_ID = "69582900fc6a094d9552f0a70876c722"
_NOW = 1_700_000_000_000
_EXPIRES = 8000
_CONCLUSIVE = 10_000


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


def _hidden(text: str) -> None:
    assert _KEY not in text
    assert _KEY[2:] not in text
    assert _MASTER not in text
    assert _MASTER[2:] not in text
    assert _AGENT not in text
    assert _AGENT[2:] not in text


async def test_set_leverage_success_changes_sim_state_with_one_send() -> None:
    adapter, venue, _clock = _trading()
    await adapter.set_leverage(_session(), _btc(), 10, MarginMode.CROSS)
    assert venue.action_calls == 1
    assert venue.coin_leverage("BTC") == {"type": "cross", "value": 10}


async def test_set_leverage_isolated_is_not_supported() -> None:
    adapter, venue, _clock = _trading()
    with pytest.raises(NotSupported) as caught:
        await adapter.set_leverage(_session(), _btc(), 10, MarginMode.ISOLATED)
    assert caught.value.operation == "set_leverage"
    assert venue.action_calls == 0


@pytest.mark.parametrize("leverage", [0, -1, True, 5.5])
async def test_set_leverage_refuses_bad_values_with_zero_sends(leverage: object) -> None:
    adapter, venue, _clock = _trading()
    with pytest.raises(ValidationFailed):
        await adapter.set_leverage(_session(), _btc(), leverage, MarginMode.CROSS)  # type: ignore[arg-type]
    assert venue.action_calls == 0


async def test_set_leverage_above_max_is_refused_with_zero_sends() -> None:
    adapter, venue, _clock = _trading()
    instrument = _btc()
    with pytest.raises(ValidationFailed):
        await adapter.set_leverage(
            _session(),
            instrument,
            instrument.max_leverage + 1,
            MarginMode.CROSS,
        )
    assert venue.action_calls == 0


async def test_set_leverage_drop_reply_is_unknown_and_later_read_shows_state() -> None:
    adapter, venue, clock = _trading()
    venue.arm("drop_reply")
    with pytest.raises(UnknownOutcome) as caught:
        await adapter.set_leverage(_session(), _btc(), 10, MarginMode.CROSS)
    assert caught.value.conclusive_after_ms == clock.now + _EXPIRES + _CONCLUSIVE
    assert venue.action_calls == 1
    assert venue.coin_leverage("BTC") == {"type": "cross", "value": 10}
    _hidden(str(caught.value) + repr(caught.value))


async def test_set_leverage_connect_failure_is_exchange_down() -> None:
    adapter, venue, _clock = _trading()
    venue.arm("fail_connect")
    with pytest.raises(ExchangeDown) as caught:
        await adapter.set_leverage(_session(), _btc(), 10, MarginMode.CROSS)
    assert venue.action_calls == 1
    assert venue.coin_leverage("BTC") == {"type": "cross", "value": 20}
    _hidden(str(caught.value) + repr(caught.value))


async def test_set_leverage_account_binding_and_secrets() -> None:
    adapter, venue, _clock = _trading()
    await adapter.set_leverage(_session(), _btc(), 10, MarginMode.CROSS)
    with pytest.raises(ValidationFailed) as caught:
        await adapter.set_leverage(_session(account_ref="acct-2"), _btc(), 5, MarginMode.CROSS)
    _hidden(str(caught.value) + repr(caught.value))
    assert venue.action_calls == 1
    with pytest.raises(ValidationFailed) as missing:
        await adapter.set_leverage(_session(secret=None), _btc(), 5, MarginMode.CROSS)
    _hidden(str(missing.value) + repr(missing.value))


async def test_place_order_with_matching_leverage_places() -> None:
    adapter, venue, _clock = _trading()
    order = await adapter.place_order(_session(), _intent(leverage=20))
    assert order.client_order_id == _CLIENT_ID
    assert venue.action_calls == 1
    assert "activeAssetData" in venue.info_calls


async def test_place_order_with_different_leverage_sends_no_order() -> None:
    adapter, venue, _clock = _trading()
    with pytest.raises(ValidationFailed) as caught:
        await adapter.place_order(_session(), _intent(leverage=10))
    text = str(caught.value)
    assert "venue leverage differs" in text
    assert "set_leverage" in text
    assert "20" in text
    assert "10" in text
    _hidden(text + repr(caught.value))
    assert venue.action_calls == 0
    assert venue.orders == {}


async def test_place_order_with_none_leverage_does_not_read_active_asset_data() -> None:
    adapter, venue, _clock = _trading()
    await adapter.place_order(_session(), _intent())
    assert "activeAssetData" not in venue.info_calls
    assert venue.action_calls == 1


async def test_repeat_placed_id_answers_from_ledger_with_no_leverage_read() -> None:
    adapter, venue, _clock = _trading()
    first = await adapter.place_order(_session(), _intent(leverage=20))
    reads = venue.info_calls.count("activeAssetData")
    second = await adapter.place_order(_session(), _intent(leverage=20))
    assert second.exchange_order_id == first.exchange_order_id
    assert venue.info_calls.count("activeAssetData") == reads
    assert venue.action_calls == 1


async def test_same_id_different_leverage_is_refused() -> None:
    adapter, venue, _clock = _trading()
    await adapter.place_order(_session(), _intent(leverage=20))
    with pytest.raises(ValidationFailed, match="different parameters"):
        await adapter.place_order(_session(), _intent(leverage=10))
    assert venue.action_calls == 1


async def test_same_id_same_leverage_returns_the_recorded_order() -> None:
    adapter, venue, _clock = _trading()
    first = await adapter.place_order(_session(), _intent(leverage=20))
    second = await adapter.place_order(_session(), _intent(leverage=20))
    assert second.exchange_order_id == first.exchange_order_id
    assert second.client_order_id == first.client_order_id
    assert venue.action_calls == 1


async def test_same_id_none_leverage_on_both_sides_returns_the_order() -> None:
    adapter, venue, _clock = _trading()
    first = await adapter.place_order(_session(), _intent())
    second = await adapter.place_order(_session(), _intent())
    assert second.exchange_order_id == first.exchange_order_id
    assert venue.action_calls == 1
    assert "activeAssetData" not in venue.info_calls


def test_set_leverage_weight_is_meta_action_and_active_asset_data() -> None:
    adapter, _venue, _clock = _trading()
    expected = info_weight("meta") + 1 + info_weight("activeAssetData")
    assert expected == 41
    assert adapter.rate_limits.default_request_weights["set_leverage"] == expected


def test_place_order_weight_adds_twenty_when_leverage_is_declared() -> None:
    adapter, _venue, _clock = _trading()
    without_leverage = (
        1 + info_weight("meta") + info_weight("userAbstraction") + info_weight("allMids")
    )
    assert without_leverage == 43
    assert adapter.rate_limits.default_request_weights["place_order"] == without_leverage + 20


async def test_set_leverage_top_level_reject_is_exchange_rejected() -> None:
    adapter, venue, _clock = _trading()
    venue.arm("top_level_err")
    with pytest.raises(ExchangeRejected) as caught:
        await adapter.set_leverage(_session(), _btc(), 10, MarginMode.CROSS)
    _hidden(str(caught.value) + repr(caught.value))
    assert venue.coin_leverage("BTC") == {"type": "cross", "value": 20}
