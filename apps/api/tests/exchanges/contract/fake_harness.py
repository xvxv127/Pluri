"""Contract harness for the labelled fake exchange. No network."""

import asyncio
from decimal import Decimal

from pydantic import SecretStr

from pluri_api.config import Settings
from pluri_api.domain.enums import ExchangeEnvironment, PositionMode
from pluri_api.domain.errors import UnknownOutcome
from pluri_api.domain.models import Instrument
from pluri_api.exchanges.fake import (
    FakeExchangeAdapter,
    FaultKind,
    FaultPlan,
    build_fake_exchange,
    default_instruments,
)
from pluri_api.exchanges.session import AdapterSession

# Yields given to a delayed task before the harness reports that none is waiting.
_DELAY_WAIT_YIELDS = 50

_SECRET = "contract-secret-do-not-leak"
_WITHDRAWAL_SECRET = "contract-withdrawal-secret-do-not-leak"


class FakeFaultInjector:
    """Arms the fake adapter's FaultPlan. Counts are the plan's own counters."""

    def __init__(self, harness: "FakeHarness") -> None:
        self._harness = harness

    def supported_kinds(self, operation: str | None = None) -> frozenset[str]:
        kinds = self._harness.plan.supported_kinds(operation)
        return frozenset(kind.value for kind in kinds)

    def supports(self, operation: str, kind: str) -> bool:
        return kind in self.supported_kinds(operation)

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

    def disconnect_with_gap(self, drop_events: bool = False) -> None:
        self._harness.adapter.inject_disconnect(drop_events=drop_events)

    async def wait_until_delay_started(self, operation: str) -> None:
        await self._harness.wait_until_delay_started(operation)

    def release_delays(self) -> None:
        self._harness.release_delays()

    def call_count(self, operation: str, account_ref: str | None = None) -> int:
        return self._harness.plan.count(operation, account_ref)

    def _arm(
        self,
        operation: str,
        kind: FaultKind,
        account_ref: str | None,
        **details: object,
    ) -> None:
        plan = self._harness.plan
        on_call = plan.count(operation, account_ref) + 1
        plan.arm(operation, on_call, kind, account_ref=account_ref, **details)


class FakeHarness:
    """In-memory fake exchange. Safe to construct once per test.

    A simulated delay waits on one event. release_delays() sets that event
    and leaves it set, so later delays on this adapter do not block.
    make_adapter() replaces the event and sets the waiting count back to zero.

    The adapter's sleep callable receives only a duration. It cannot tell
    which operation is waiting, so the waiting count is for every delay.
    """

    def __init__(self, position_mode: PositionMode = PositionMode.ONE_WAY) -> None:
        self._mode = position_mode
        self._plan = FaultPlan()
        self._adapter: FakeExchangeAdapter | None = None
        self._paused = asyncio.Event()
        self._waiting = 0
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

    @property
    def delays_waiting(self) -> int:
        """How many simulated sleeps are inside their wait right now."""
        return self._waiting

    async def wait_until_delay_started(self, operation: str) -> None:
        """Yield until a delay is waiting. The sleep cannot name `operation`."""
        for _yield in range(_DELAY_WAIT_YIELDS):
            if self._waiting >= 1:
                return
            await asyncio.sleep(0)
        raise AssertionError(f"no delay was waiting for {operation}")

    def release_delays(self) -> None:
        """Unblock waiting delays. Later delays on this adapter do not block.

        make_adapter() resets the event, so the next adapter waits again.
        """
        self._paused.set()

    def make_adapter(self) -> FakeExchangeAdapter:
        self._plan = FaultPlan()
        self._paused = asyncio.Event()
        self._waiting = 0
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
        return [item for item in default_instruments() if item.api_tradable]

    def set_market(self, symbol: str, mid_price: Decimal, spread: Decimal) -> None:
        self.adapter.set_price(symbol, mid_price, spread)

    def client_id(self, label: str) -> str:
        """The fake accepts the test label unchanged."""
        return label

    def advance_past_conclusive(self, error: UnknownOutcome) -> None:
        del error

    @property
    def fault_injector(self) -> FakeFaultInjector:
        return self._injector

    async def _sleep(self, _seconds: Decimal) -> None:
        """Block until release_delays(). Only the duration is known, not the operation."""
        self._waiting += 1
        try:
            await self._paused.wait()
        finally:
            self._waiting -= 1
