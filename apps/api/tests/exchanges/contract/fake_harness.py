"""Contract harness for the labelled fake exchange. No network."""

import asyncio
from decimal import Decimal

from pydantic import SecretStr

from pluri_api.config import Settings
from pluri_api.domain.enums import ExchangeEnvironment, PositionMode
from pluri_api.domain.models import Instrument
from pluri_api.exchanges.fake import (
    FakeExchangeAdapter,
    FaultKind,
    FaultPlan,
    build_fake_exchange,
)
from pluri_api.exchanges.fake.adapter import _default_instruments
from pluri_api.exchanges.fake.faults import SUPPORTED_KINDS
from pluri_api.exchanges.session import AdapterSession

_SECRET = "contract-secret-do-not-leak"
_WITHDRAWAL_SECRET = "contract-withdrawal-secret-do-not-leak"


class FakeFaultInjector:
    """Arms the fake adapter's FaultPlan. Counts are the plan's own counters."""

    def __init__(self, harness: "FakeHarness") -> None:
        self._harness = harness

    def supported_kinds(self) -> frozenset[str]:
        return frozenset(kind.value for kinds in SUPPORTED_KINDS.values() for kind in kinds)

    def supports(self, operation: str, kind: str) -> bool:
        allowed = SUPPORTED_KINDS.get(operation)
        if allowed is None:
            return False
        return any(item.value == kind for item in allowed)

    def arm_timeout_after_send(self, operation: str, account_ref: str | None = None) -> None:
        self._arm(operation, FaultKind.TIMEOUT_AFTER_SEND, account_ref)

    def arm_timeout_before_send(self, operation: str, account_ref: str | None = None) -> None:
        self._arm(operation, FaultKind.TIMEOUT_BEFORE_SEND, account_ref)

    def arm_reject(self, operation: str, account_ref: str | None = None) -> None:
        self._arm(operation, FaultKind.REJECT, account_ref, exchange_text="rejected")

    def arm_rate_limit(self, operation: str, account_ref: str | None = None) -> None:
        self._arm(operation, FaultKind.RATE_LIMITED, account_ref, retry_after=1)

    def arm_partial_fill(
        self,
        operation: str,
        fraction: Decimal,
        account_ref: str | None = None,
    ) -> None:
        self._arm(operation, FaultKind.PARTIAL_FILL, account_ref, fill_fraction=fraction)

    def arm_stale_lookup(self, count: int, account_ref: str | None = None) -> None:
        self._arm(
            "get_order_by_client_id",
            FaultKind.STALE_LOOKUP,
            account_ref,
            stale_lookups=count,
        )

    def arm_auth_failure(self, operation: str, account_ref: str | None = None) -> None:
        self._arm(operation, FaultKind.AUTH_FAILED, account_ref)

    def arm_exchange_down(self, operation: str, account_ref: str | None = None) -> None:
        self._arm(operation, FaultKind.EXCHANGE_DOWN, account_ref)

    def arm_delay(self, operation: str, seconds: Decimal, account_ref: str | None = None) -> None:
        self._harness.expect_delay(operation)
        self._arm(operation, FaultKind.DELAY, account_ref, delay_seconds=seconds)

    def disconnect_with_gap(self, drop_events: bool = False) -> None:
        self._harness.adapter.inject_disconnect(drop_events=drop_events)

    async def wait_until_delay_started(self, operation: str) -> None:
        await self._harness.delay_event(operation).wait()

    def release_delays(self) -> None:
        self._harness.release_delays()

    def call_count(self, operation: str, account_ref: str | None = None) -> int:
        plan = self._harness.plan
        if account_ref is None:
            return plan._global_counts.get(operation, 0)
        return plan._account_counts.get((operation, account_ref), 0)

    def _arm(
        self,
        operation: str,
        kind: FaultKind,
        account_ref: str | None,
        **details: object,
    ) -> None:
        plan = self._harness.plan
        if account_ref is None:
            on_call = plan._global_counts.get(operation, 0) + 1
        else:
            on_call = plan._account_counts.get((operation, account_ref), 0) + 1
        plan.arm(operation, on_call, kind, account_ref=account_ref, **details)


class FakeHarness:
    """In-memory fake exchange. Safe to construct once per test."""

    def __init__(self, position_mode: PositionMode = PositionMode.ONE_WAY) -> None:
        self._mode = position_mode
        self._plan = FaultPlan()
        self._adapter: FakeExchangeAdapter | None = None
        self._paused = asyncio.Event()
        self._delay_started: dict[str, asyncio.Event] = {}
        self._delay_queue: list[str] = []
        self._injector = FakeFaultInjector(self)

    @property
    def name(self) -> str:
        if self._mode is PositionMode.HEDGE:
            return "fake-hedge"
        return "fake"

    @property
    def plan(self) -> FaultPlan:
        return self._plan

    @property
    def adapter(self) -> FakeExchangeAdapter:
        if self._adapter is None:
            raise RuntimeError("make_adapter before using the fake harness")
        return self._adapter

    def expect_delay(self, operation: str) -> None:
        self._delay_queue.append(operation)
        self.delay_event(operation)

    def delay_event(self, operation: str) -> asyncio.Event:
        event = self._delay_started.get(operation)
        if event is None:
            event = asyncio.Event()
            self._delay_started[operation] = event
        return event

    def release_delays(self) -> None:
        self._paused.set()

    def make_adapter(self) -> FakeExchangeAdapter:
        self._plan = FaultPlan()
        self._paused = asyncio.Event()
        self._delay_started = {}
        self._delay_queue = []
        self._adapter = build_fake_exchange(
            True,
            settings=Settings(environment="test"),
            position_mode=self._mode,
            fault_plan=self._plan,
            sleep=self._sleep,
        )
        return self._adapter

    def make_session(self, account_ref: str) -> AdapterSession:
        secret = SecretStr(_SECRET)
        return AdapterSession(
            account_ref=account_ref,
            exchange_code="fake",
            environment=ExchangeEnvironment.TESTNET,
            secrets={"api_key": secret, "api_secret": secret},
        )

    def secret_values(self) -> list[str]:
        return [_SECRET, _WITHDRAWAL_SECRET]

    def account_position_mode(self, account_ref: str) -> PositionMode:
        if account_ref == "":
            raise ValueError("account_ref is required")
        return self._mode

    def seed_account(self, account_ref: str, balance: Decimal) -> None:
        account = self.adapter._account(self.make_session(account_ref))
        asset = self.instruments()[0].margin_asset
        account.wallet[asset] = balance

    def make_session_with_withdrawal_permission(self) -> AdapterSession | None:
        secret = SecretStr(_SECRET)
        marked = SecretStr(_WITHDRAWAL_SECRET)
        return AdapterSession(
            account_ref="acct-withdraw",
            exchange_code="fake",
            environment=ExchangeEnvironment.TESTNET,
            secrets={
                "api_key": secret,
                "api_secret": secret,
                "withdrawal_permission": marked,
            },
        )

    def instruments(self) -> list[Instrument]:
        return [item for item in _default_instruments() if item.api_tradable]

    def set_market(self, symbol: str, mid_price: Decimal, spread: Decimal) -> None:
        self.adapter.set_price(symbol, mid_price, spread)

    @property
    def fault_injector(self) -> FakeFaultInjector:
        return self._injector

    async def _sleep(self, _seconds: Decimal) -> None:
        operation = self._delay_queue.pop(0) if self._delay_queue else ""
        self.delay_event(operation).set()
        await self._paused.wait()
