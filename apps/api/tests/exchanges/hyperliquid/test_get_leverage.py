"""Offline Hyperliquid get_leverage. SIMULATED venue replies. No network."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from eth_account import Account
from pydantic import SecretStr
from tests.exchanges.hyperliquid.fixture_info import load_json
from tests.exchanges.hyperliquid.sim_venue import SimVenue

from pluri_api.domain.enums import ExchangeEnvironment, MarginMode
from pluri_api.domain.errors import ExchangeDown, NotSupported, ValidationFailed
from pluri_api.domain.models import Instrument, LeverageSetting
from pluri_api.exchanges.hyperliquid.adapter import AGENT_SECRET_NAME, HyperliquidAdapter
from pluri_api.exchanges.hyperliquid.info_client import HyperliquidNetwork, info_weight
from pluri_api.exchanges.hyperliquid.instruments import parse_universe
from pluri_api.exchanges.hyperliquid.nonce import NonceManager
from pluri_api.exchanges.session import AdapterSession

_MASTER = "0x" + "11" * 20
_KEY = "0x" + ("cd" * 32)
_AGENT = Account.from_key(_KEY).address
_NOW = 1_700_000_000_000


class _MsClock:
    def __init__(self, now: int = _NOW) -> None:
        self.now = now

    def __call__(self) -> int:
        return self.now


class _Guard:
    async def ensure_within_limit(self) -> None:
        return None


class _FixedInfo:
    """SIMULATED info client. Returns one fixed activeAssetData payload."""

    SIMULATED = True

    def __init__(self, payload: object) -> None:
        self.payload = payload
        self.calls: list[str] = []

    async def post_info(self, request_type: str, **params: object) -> object:
        del params
        self.calls.append(request_type)
        if request_type == "activeAssetData":
            return self.payload
        raise ExchangeDown("hyperliquid is unavailable")


def _utc() -> datetime:
    return datetime(2026, 12, 19, tzinfo=UTC)


def _btc() -> Instrument:
    raw = load_json("testnet/meta.json")
    assert isinstance(raw, dict)
    for item in parse_universe(raw):
        if item.instrument.venue_symbol == "BTC":
            return item.instrument
    raise AssertionError("BTC is missing from the recorded universe")


def _session(*, secret: str | None = _KEY) -> AdapterSession:
    secrets = {} if secret is None else {AGENT_SECRET_NAME: SecretStr(secret)}
    return AdapterSession(
        account_ref="acct-1",
        exchange_code="hyperliquid",
        environment=ExchangeEnvironment.TESTNET,
        secrets=secrets,
    )


def _trading(venue: SimVenue | None = None) -> tuple[HyperliquidAdapter, SimVenue]:
    clock = _MsClock() if venue is None else venue.clock
    assert isinstance(clock, _MsClock)
    client = venue or SimVenue(clock, agent_address=_AGENT)
    client.set_mid("BTC", Decimal("46027.5"))
    adapter = HyperliquidAdapter(
        HyperliquidNetwork.TESTNET,
        _MASTER,
        client,
        _utc,
        exchange_client=client,
        nonce_manager=NonceManager(clock),
        skew_guard=_Guard(),
        ms_clock=clock,
    )
    return adapter, client


def _read_only(info: object) -> HyperliquidAdapter:
    return HyperliquidAdapter(HyperliquidNetwork.TESTNET, _MASTER, info, _utc)


async def test_get_leverage_reads_cross_without_signing() -> None:
    adapter, venue = _trading()
    setting = await adapter.get_leverage(_session(), _btc())
    assert setting == LeverageSetting(leverage=20, margin_mode=MarginMode.CROSS)
    assert venue.action_calls == 0
    assert "activeAssetData" in venue.info_calls


async def test_get_leverage_reads_isolated_without_guessing() -> None:
    adapter, venue = _trading()
    venue.set_coin_leverage("BTC", "isolated", 5)
    setting = await adapter.get_leverage(_session(secret=None), _btc())
    assert setting == LeverageSetting(leverage=5, margin_mode=MarginMode.ISOLATED)
    assert venue.action_calls == 0


async def test_read_only_adapter_can_get_leverage() -> None:
    payload = {
        "availableToTrade": ["1", "1"],
        "coin": "BTC",
        "leverage": {"type": "cross", "value": 7},
        "markPx": "1",
        "maxTradeSzs": ["1", "1"],
        "user": _MASTER,
    }
    info = _FixedInfo(payload)
    adapter = _read_only(info)
    setting = await adapter.get_leverage(_session(secret=None), _btc())
    assert setting == LeverageSetting(leverage=7, margin_mode=MarginMode.CROSS)
    assert info.calls == ["activeAssetData"]


async def test_get_leverage_unparsable_reply_is_validation_failed() -> None:
    info = _FixedInfo({"coin": "BTC"})
    adapter = _read_only(info)
    with pytest.raises(ValidationFailed, match="could not be read"):
        await adapter.get_leverage(_session(secret=None), _btc())


async def test_get_leverage_mismatching_coin_is_validation_failed() -> None:
    payload = {
        "coin": "ETH",
        "leverage": {"type": "cross", "value": 7},
    }
    info = _FixedInfo(payload)
    adapter = _read_only(info)
    with pytest.raises(ValidationFailed, match="could not be read"):
        await adapter.get_leverage(_session(secret=None), _btc())


async def test_get_leverage_info_failure_is_exchange_down() -> None:
    adapter, venue = _trading()
    venue.info_fail("activeAssetData", after=0)
    with pytest.raises(ExchangeDown):
        await adapter.get_leverage(_session(), _btc())
    assert venue.action_calls == 0


async def test_get_leverage_rejects_a_foreign_instrument() -> None:
    adapter, venue = _trading()
    foreign = _btc().model_copy(update={"exchange_code": "other-venue"})
    with pytest.raises(ValidationFailed, match="not a hyperliquid instrument"):
        await adapter.get_leverage(_session(), foreign)
    assert venue.info_calls == []


def test_get_leverage_weight_is_active_asset_data() -> None:
    adapter, _venue = _trading()
    assert info_weight("activeAssetData") == 20
    assert adapter.rate_limits.default_request_weights["get_leverage"] == 20
    read_only = _read_only(_FixedInfo({}))
    assert read_only.rate_limits.default_request_weights["get_leverage"] == 20


async def test_default_get_leverage_on_a_stub_raises_not_supported() -> None:
    from tests.exchanges.test_adapter_contract import TestStubAdapter

    adapter = TestStubAdapter()
    with pytest.raises(NotSupported) as caught:
        await adapter.get_leverage(_session(), _btc())
    assert caught.value.operation == "get_leverage"
