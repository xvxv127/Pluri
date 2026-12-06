"""Contract harness for the labelled fake exchange. No network."""

import asyncio
from decimal import Decimal

from pydantic import SecretStr

from pluri_api.config import Settings
from pluri_api.domain.enums import ExchangeEnvironment, PositionMode
from pluri_api.domain.models import Instrument
from pluri_api.exchanges.base import ExchangeAdapter
from pluri_api.exchanges.fake import FaultKind, FaultPlan, build_fake_exchange
from pluri_api.exchanges.fake.adapter import _default_instruments
from pluri_api.exchanges.session import AdapterSession

_SECRET = "contract-secret-do-not-leak"


class FakeFaultInjector:
    """Arms the fake adapter's FaultPlan. Counts are the plan's own counters."""

    def __init__(self, harness: "FakeHarness") -> None:
        self._harness = harness

    def supported_kinds(self) -> frozenset[str]:
        return frozenset(
            {
                FaultKind.DELAY.value,
                FaultKind.TIMEOUT_BEFORE_SEND.value,
                FaultKind.TIMEOUT_AFTER_SEND.value,
                FaultKind.REJECT.value,
                FaultKind.RATE_LIMITED.value,
                FaultKind.EXCHANGE_DOWN.value,
                FaultKind.AUTH_FAILED.value,
                FaultKind.PARTIAL_FILL.value,
                FaultKind.STALE_LOOKUP.value,
            }
        )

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
        self._arm(operation, FaultKind.DELAY, account_ref, delay_seconds=seconds)

    def disconnect_with_gap(self) -> None:
        adapter = self._harness.adapter
        adapter.inject_disconnect(drop_events=False)

    def call_count(self, operation: str) -> int:
        return self._harness.plan._global_counts.get(operation, 0)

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
        self._adapter: ExchangeAdapter | None = None
        self._paused = asyncio.Event()
        self._injector = FakeFaultInjector(self)
        self.delay_started = False

    @property
    def name(self) -> str:
        if self._mode is PositionMode.HEDGE:
            return "fake-hedge"
        return "fake"

    @property
    def plan(self) -> FaultPlan:
        return self._plan

    @property
    def adapter(self) -> ExchangeAdapter:
        if self._adapter is None:
            raise RuntimeError("make_adapter before using the fake harness")
        return self._adapter

    def make_adapter(self) -> ExchangeAdapter:
        self._plan = FaultPlan()
        self.delay_started = False
        self._paused = asyncio.Event()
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

    def instruments(self) -> list[Instrument]:
        return [item for item in _default_instruments() if item.api_tradable]

    def set_market(self, symbol: str, mid_price: Decimal, spread: Decimal) -> None:
        adapter = self.adapter
        set_price = getattr(adapter, "set_price")
        set_price(symbol, mid_price, spread)

    @property
    def fault_injector(self) -> FakeFaultInjector:
        return self._injector

    async def _sleep(self, seconds: Decimal) -> None:
        self.delay_started = True
        await self._paused.wait()


def secret_text() -> str:
    """The secret planted in fake sessions. Contract tests assert it never leaks."""
    return _SECRET
