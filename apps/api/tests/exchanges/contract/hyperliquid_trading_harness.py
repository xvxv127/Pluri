"""Contract harness for the Hyperliquid trading adapter against SimVenue."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal

from eth_account import Account
from pydantic import SecretStr
from tests.exchanges.hyperliquid.fixture_info import load_json
from tests.exchanges.hyperliquid.sim_venue import SimVenue

from pluri_api.domain.enums import ExchangeEnvironment, PositionMode
from pluri_api.domain.errors import UnknownOutcome
from pluri_api.domain.models import Instrument
from pluri_api.exchanges.base import ExchangeAdapter
from pluri_api.exchanges.hyperliquid.adapter import AGENT_SECRET_NAME, HyperliquidAdapter
from pluri_api.exchanges.hyperliquid.info_client import HyperliquidNetwork
from pluri_api.exchanges.hyperliquid.instruments import parse_universe
from pluri_api.exchanges.hyperliquid.nonce import NonceManager
from pluri_api.exchanges.session import AdapterSession

_MASTER = "0x" + "11" * 20
_KEY = "0x" + ("cd" * 32)
_AGENT = Account.from_key(_KEY).address
_NOW = 1_700_000_000_000
_DELAY_WAIT_YIELDS = 50

_READ_OPS = frozenset(
    {
        "validate_credentials",
        "ping",
        "list_instruments",
        "get_balances",
        "get_positions",
        "get_open_orders",
        "get_leverage",
        "get_order_by_client_id",
        "get_order_by_venue_id",
        "get_fills",
        "get_funding_payments",
    }
)
_WRITE_OPS = frozenset({"place_order", "cancel_order", "cancel_all", "close_position"})
_WRITE_KINDS = frozenset(
    {
        "REJECT",
        "RATE_LIMITED",
        "TIMEOUT_AFTER_SEND",
        "EXCHANGE_DOWN",
        "DELAY",
        "PARTIAL_FILL",
    }
)
_READ_KINDS = frozenset({"EXCHANGE_DOWN"})
_LOOKUP_KINDS = frozenset({"EXCHANGE_DOWN", "STALE_LOOKUP"})


class _MsClock:
    def __init__(self, now: int = _NOW) -> None:
        self.now = now

    def __call__(self) -> int:
        return self.now


class _Guard:
    async def ensure_within_limit(self) -> None:
        return None


class HyperliquidTradingFaultInjector:
    """Maps contract fault names onto SimVenue faults."""

    def __init__(self, harness: HyperliquidTradingHarness) -> None:
        self._harness = harness

    def supported_kinds(self, operation: str | None = None) -> frozenset[str]:
        if operation is None:
            return _WRITE_KINDS | _READ_KINDS | _LOOKUP_KINDS
        if operation in _WRITE_OPS:
            if operation in {"cancel_order", "cancel_all"}:
                return _WRITE_KINDS - {"PARTIAL_FILL"}
            return _WRITE_KINDS | {"AUTH_FAILED"}
        if operation == "get_order_by_client_id":
            return _LOOKUP_KINDS
        if operation in _READ_OPS:
            return _READ_KINDS
        return frozenset()

    def supports(self, operation: str, kind: str) -> bool:
        return kind in self.supported_kinds(operation)

    def arm_timeout_after_send(self, operation: str, account_ref: str | None = None) -> None:
        del account_ref
        self._arm_action(operation, lambda: self._harness.venue.arm("drop_reply"))

    def arm_timeout_before_send(self, operation: str, account_ref: str | None = None) -> None:
        del account_ref
        self._arm_action(operation, lambda: self._harness.venue.arm("fail_connect"))

    def arm_reject(self, operation: str, account_ref: str | None = None) -> None:
        del account_ref
        self._arm_action(operation, lambda: self._harness.venue.arm("top_level_err"))

    def arm_rate_limit(self, operation: str, account_ref: str | None = None) -> None:
        del account_ref
        self._arm_action(operation, lambda: self._harness.venue.arm("rate_limit"))

    def arm_partial_fill(
        self,
        operation: str,
        fraction: Decimal,
        account_ref: str | None = None,
    ) -> None:
        del account_ref
        self._arm_action(
            operation,
            lambda: self._harness.venue.arm("partial_fill_reply", fraction=fraction),
        )

    def arm_stale_lookup(self, count: int, account_ref: str | None = None) -> None:
        del account_ref
        self._harness.venue.arm_stale_lookup(count)

    def arm_auth_failure(self, operation: str, account_ref: str | None = None) -> None:
        del account_ref
        if operation in {"place_order", "close_position"}:
            self._arm_action(operation, lambda: self._harness.venue.arm("auth_fail"))
            return
        if operation == "ping":
            self._harness.venue.arm_auth_fail_info()

    def arm_exchange_down(self, operation: str, account_ref: str | None = None) -> None:
        del account_ref
        if operation in _WRITE_OPS:
            self._arm_action(operation, lambda: self._harness.venue.arm("fail_connect"))
            return
        request = _INFO_FOR_OPERATION.get(operation)
        if request is None:
            self._harness.venue.info_fail("allMids", after=0)
            return
        self._harness.venue.info_fail(request, after=0)

    def arm_delay(self, operation: str, seconds: Decimal, account_ref: str | None = None) -> None:
        del seconds, account_ref
        self._arm_action(operation, self._harness.venue.arm_delay)

    def _arm_action(self, operation: str, arm: Callable[[], None]) -> None:
        # close_position first opens nothing here, but the contract _call places
        # an opening order before the close. Hold the fault until the close runs.
        if operation == "close_position":
            self._harness._pending_close_fault = arm
            return
        arm()

    def apply_pending_close_fault(self) -> None:
        pending = self._harness._pending_close_fault
        self._harness._pending_close_fault = None
        if pending is not None:
            pending()

    def disconnect_with_gap(self, drop_events: bool = False) -> None:
        del drop_events

    async def wait_until_delay_started(self, operation: str) -> None:
        del operation
        for _yield in range(_DELAY_WAIT_YIELDS):
            if self._harness.venue.delay_started.is_set():
                return
            await asyncio.sleep(0)
        raise AssertionError("no delay was waiting")

    def release_delays(self) -> None:
        self._harness.venue.release_delays()

    def call_count(self, operation: str, account_ref: str | None = None) -> int:
        del account_ref
        return self._harness.counts.get(operation, 0)


_INFO_FOR_OPERATION = {
    "validate_credentials": "extraAgents",
    "ping": "allMids",
    "list_instruments": "meta",
    "get_balances": "spotClearinghouseState",
    "get_positions": "clearinghouseState",
    "get_open_orders": "frontendOpenOrders",
    "get_leverage": "activeAssetData",
    "get_order_by_client_id": "orderStatus",
    "get_order_by_venue_id": "orderStatus",
    "get_fills": "userFillsByTime",
    "get_funding_payments": "userFunding",
}


class HyperliquidTradingHarness:
    """Trading adapter with SimVenue as both info and exchange client."""

    def __init__(self) -> None:
        self.clock = _MsClock()
        self.venue = SimVenue(self.clock, agent_address=_AGENT)
        self._nonces = NonceManager(self.clock)
        self.counts: dict[str, int] = {}
        self._adapter: HyperliquidAdapter | None = None
        self._injector = HyperliquidTradingFaultInjector(self)
        self._pending_close_fault: Callable[[], None] | None = None
        self._instruments = self._load_instruments()
        # Contract intents request the instrument maximum. Seed that so the
        # venue leverage check can pass. A fresh SimVenue still defaults to 20.
        for item in self._instruments:
            if item.venue_symbol == "BTC":
                self.venue.set_coin_leverage("BTC", "cross", item.max_leverage)

    @property
    def name(self) -> str:
        return "hyperliquid-trading"

    def make_adapter(self) -> ExchangeAdapter:
        self._pending_close_fault = None
        adapter = HyperliquidAdapter(
            HyperliquidNetwork.TESTNET,
            _MASTER,
            self.venue,
            self._utc,
            exchange_client=self.venue,
            nonce_manager=self._nonces,
            skew_guard=_Guard(),
            ms_clock=self.clock,
        )
        self._adapter = _CountingAdapter(adapter, self)
        return self._adapter

    def make_session(self, account_ref: str) -> AdapterSession:
        return AdapterSession(
            account_ref=account_ref,
            exchange_code="hyperliquid",
            environment=ExchangeEnvironment.TESTNET,
            secrets={AGENT_SECRET_NAME: SecretStr(_KEY)},
        )

    def secret_values(self) -> list[str]:
        return [_KEY]

    def account_position_mode(self, account_ref: str) -> PositionMode:
        if account_ref == "":
            raise ValueError("account_ref is required")
        return PositionMode.ONE_WAY

    def seed_account(self, account_ref: str, balance: Decimal) -> None:
        if account_ref == "":
            raise ValueError("account_ref is required")
        self.venue.equity = balance

    def make_session_with_withdrawal_permission(self) -> AdapterSession | None:
        return None

    def instruments(self) -> list[Instrument]:
        return [item for item in self._instruments if item.venue_symbol == "BTC"]

    def set_market(self, symbol: str, mid_price: Decimal, spread: Decimal) -> None:
        del spread
        coin = symbol
        for item in self._instruments:
            if item.canonical_symbol == symbol:
                coin = item.venue_symbol
                break
        self.venue.set_mid(coin, mid_price)

    def client_id(self, label: str) -> str:
        return hashlib.sha256(label.encode()).hexdigest()[:32]

    def advance_past_conclusive(self, error: UnknownOutcome) -> None:
        conclusive = error.conclusive_after_ms
        if conclusive is not None and self.clock.now < conclusive:
            self.clock.now = conclusive

    @property
    def fault_injector(self) -> HyperliquidTradingFaultInjector:
        return self._injector

    def _utc(self) -> datetime:
        return datetime.fromtimestamp(self.clock.now / 1000, tz=UTC)

    def _load_instruments(self) -> list[Instrument]:
        raw = load_json("testnet/meta.json")
        if not isinstance(raw, dict):
            raise AssertionError("meta fixture must be an object")
        return [item.instrument for item in parse_universe(raw)]


class _CountingAdapter:
    """Counts adapter operations for the contract fault injector."""

    def __init__(self, inner: HyperliquidAdapter, harness: HyperliquidTradingHarness) -> None:
        self._inner = inner
        self._harness = harness

    def __getattr__(self, name: str) -> object:
        value = getattr(self._inner, name)
        if name not in _READ_OPS | _WRITE_OPS:
            return value
        if not callable(value):
            return value

        async def wrapped(*args: object, **kwargs: object) -> object:
            if name == "close_position":
                self._harness._injector.apply_pending_close_fault()
            self._harness.counts[name] = self._harness.counts.get(name, 0) + 1
            return await value(*args, **kwargs)

        return wrapped

    @property
    def exchange_code(self) -> str:
        return self._inner.exchange_code

    @property
    def capabilities(self):
        return self._inner.capabilities

    @property
    def rate_limits(self):
        return self._inner.rate_limits

    def map_error(self, exc: Exception):
        return self._inner.map_error(exc)
