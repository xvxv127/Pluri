"""Fakes and store fixtures for executor tests. SIMULATED. Not a real exchange."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from uuid import UUID

from pydantic import SecretStr
from tests.engine.postgres_db import psycopg_module
from tests.pause_support import AllowAllGate

from pluri_api.domain.enums import (
    ExchangeEnvironment,
    MarginMode,
    OrderSide,
    OrderStatus,
    OrderType,
    RequestType,
    TimeInForce,
)
from pluri_api.domain.models import ExchangeOrder, Instrument, OrderIntent
from pluri_api.engine.enums import LegStatus
from pluri_api.engine.executor import Executor, ExecutorConfig
from pluri_api.engine.models import Action, EngineEvent, Leg
from pluri_api.engine.pause import PauseGate
from pluri_api.engine.presend import PreSendResult
from pluri_api.engine.repository import EngineRepository, StorageBusy
from pluri_api.engine.specs import (
    CancelAllSpec,
    CancelSpec,
    LegSpec,
    OrderSpec,
    SetLeverageSpec,
)
from pluri_api.exchanges.session import AdapterSession

USER = "user-1"
OTHER_USER = "user-2"
NOW = 1_000_000
FINGERPRINT = "fp-exec"
PRICE = Decimal("12.5")
QUANTITY = Decimal("1")


class AllowAllOpenChecker:
    """TEST ONLY. Lets existing executor tests keep sending OPEN orders."""

    def __repr__(self) -> str:
        return "AllowAllOpenChecker()"

    async def check(
        self,
        leg: object,
        spec: object,
        session: object,
        adapter: object,
    ) -> PreSendResult:
        del leg, spec, session, adapter
        return PreSendResult(ok=True, reason_code="")


class CrashNow(BaseException):
    """TEST ONLY. Crash injection. Not an Exception, so send_leg does not catch it."""


class FakeClock:
    def __init__(self, now: int = NOW) -> None:
        self._now = now

    def now_ms(self) -> int:
        return self._now


class FakeSleeper:
    def __init__(self, clock: FakeClock | None = None) -> None:
        self.calls: list[float] = []
        self._clock = clock

    async def sleep(self, seconds: float) -> None:
        self.calls.append(seconds)
        if self._clock is not None:
            self._clock._now += int(seconds * 1000)


def fake_instrument(exchange_code: str = "fake") -> Instrument:
    return Instrument.model_validate(
        {
            "canonical_symbol": "FAKE-AAA",
            "exchange_code": exchange_code,
            "venue_symbol": "FAKE-AAA",
            "tick_size": "0.1",
            "lot_size": "0.001",
            "min_notional": "10",
            "max_leverage": 50,
            "contract_multiplier": "1",
            "margin_asset": "USDC",
            "api_tradable": True,
        }
    )


def plan_intent(
    *,
    client_order_id: str = "planid",
    quantity: Decimal = QUANTITY,
    exchange_code: str = "fake",
) -> OrderIntent:
    return OrderIntent.model_validate(
        {
            "client_order_id": client_order_id,
            "instrument": fake_instrument(exchange_code),
            "order_side": OrderSide.BUY,
            "order_type": OrderType.LIMIT,
            "quantity": quantity,
            "limit_price": PRICE,
            "time_in_force": TimeInForce.GTC,
            "reduce_only": False,
        }
    )


def pending_exec_leg(
    *,
    request_id: UUID,
    leg_id: UUID,
    account_ref: str = "acct-1",
    quantity: Decimal = QUANTITY,
) -> Leg:
    return Leg(
        request_id=request_id,
        leg_id=leg_id,
        account_ref=account_ref,
        exchange_code="fake",
        quantity=quantity,
        status=LegStatus.PENDING,
        filled_quantity=Decimal("0"),
    )


def make_order(
    intent: OrderIntent,
    *,
    status: OrderStatus,
    filled: Decimal,
    exchange_order_id: str | None = "oid-1",
) -> ExchangeOrder:
    return ExchangeOrder.model_validate(
        {
            "exchange_order_id": exchange_order_id,
            "client_order_id": intent.client_order_id,
            "instrument_symbol": intent.instrument.canonical_symbol,
            "order_side": intent.order_side,
            "order_type": intent.order_type,
            "reduce_only": intent.reduce_only,
            "limit_price": intent.limit_price,
            "time_in_force": intent.time_in_force,
            "status": status,
            "quantity": intent.quantity,
            "filled_quantity": filled,
            "raw_status": status.value,
        }
    )


@dataclass
class ScriptedAdapter:
    """SIMULATED adapter. Records the intent and returns a scripted result."""

    exchange_code: str = "fake"
    result: ExchangeOrder | None = None
    error: BaseException | None = None
    status: OrderStatus = OrderStatus.FILLED
    filled: Decimal | None = None
    on_place: Callable[[OrderIntent], object] | None = None
    gate: asyncio.Event | None = None
    started: asyncio.Event | None = None
    calls: list[OrderIntent] = field(default_factory=list)
    call_times_ms: list[int] = field(default_factory=list)
    clock: FakeClock | None = None

    async def place_order(self, session: AdapterSession, intent: OrderIntent) -> ExchangeOrder:
        del session
        self.calls.append(intent)
        if self.clock is not None:
            self.call_times_ms.append(self.clock.now_ms())
        if self.started is not None:
            self.started.set()
        if self.gate is not None:
            await self.gate.wait()
        if self.on_place is not None:
            maybe = self.on_place(intent)
            if asyncio.iscoroutine(maybe):
                await maybe
        if self.error is not None:
            raise self.error
        if self.result is not None:
            return self.result
        filled = self.filled
        if filled is None:
            filled = intent.quantity if self.status is OrderStatus.FILLED else Decimal("0")
        return make_order(intent, status=self.status, filled=filled)


class FakeProvider:
    """SIMULATED session provider. Credentials never leave this fake."""

    def __init__(
        self,
        adapters: dict[str, ScriptedAdapter] | None = None,
        *,
        fail: bool = False,
        default: ScriptedAdapter | None = None,
    ) -> None:
        self.adapters = adapters or {}
        self.fail = fail
        self.default = default or ScriptedAdapter()
        self.opened: list[tuple[str, str, str]] = []

    @asynccontextmanager
    async def open(
        self, user_id: str, account_ref: str, exchange_code: str
    ) -> AsyncIterator[tuple[ScriptedAdapter, AdapterSession]]:
        self.opened.append((user_id, account_ref, exchange_code))
        if self.fail:
            raise RuntimeError("provider down")
        adapter = self.adapters.get(account_ref, self.default)
        session = AdapterSession(
            account_ref=account_ref,
            exchange_code=exchange_code,
            environment=ExchangeEnvironment.TESTNET,
            secrets={"api_key": SecretStr("test-only-secret")},
        )
        yield adapter, session


class FaultRepo:
    """TEST ONLY wrapper. Injects storage faults and crashes."""

    def __init__(self, inner: EngineRepository) -> None:
        self.inner = inner
        self.busy_on_started = 0
        self.busy_on_outcome = 0
        self.busy_after_started_commit = False
        self.integrity_on_started = False
        self.crash_before_started = False
        self.crash_after_started = False
        self.crash_before_outcome = False
        self.crash_after_outcome = False
        self.advance_clock_after_started_ms = 0
        self.clock: FakeClock | None = None
        self.started_writes = 0
        self.outcome_writes = 0

    def __getattr__(self, name: str) -> object:
        return getattr(self.inner, name)

    async def create_action(self, *args: object, **kwargs: object):
        return await self.inner.create_action(*args, **kwargs)  # type: ignore[arg-type]

    async def get_action(self, user_id: str, request_id: UUID):
        return await self.inner.get_action(user_id, request_id)

    async def get_leg(self, user_id: str, leg_id: UUID) -> Leg:
        return await self.inner.get_leg(user_id, leg_id)

    async def list_events(self, user_id: str, leg_id: UUID):
        return await self.inner.list_events(user_id, leg_id)

    async def list_open_attempts_for_recovery(self):
        return await self.inner.list_open_attempts_for_recovery()

    async def apply_event(self, leg_id: UUID, event: EngineEvent, now_ms: int) -> Leg:
        name = type(event).__name__
        if name == "AttemptStarted":
            if self.crash_before_started:
                raise CrashNow()
            if self.integrity_on_started:
                from pluri_api.engine.repository import StorageIntegrityError

                raise StorageIntegrityError("storage integrity check failed")
            if self.busy_on_started > 0:
                self.busy_on_started -= 1
                raise StorageBusy("storage is busy")
            stored = await self.inner.apply_event(leg_id, event, now_ms)
            self.started_writes += 1
            if self.busy_after_started_commit:
                self.busy_after_started_commit = False
                raise StorageBusy("storage is busy")
            if self.crash_after_started:
                raise CrashNow()
            if self.advance_clock_after_started_ms and self.clock is not None:
                self.clock._now += self.advance_clock_after_started_ms
            return stored
        if self.crash_before_outcome:
            raise CrashNow()
        if self.busy_on_outcome > 0:
            self.busy_on_outcome -= 1
            raise StorageBusy("storage is busy")
        stored = await self.inner.apply_event(leg_id, event, now_ms)
        self.outcome_writes += 1
        if self.crash_after_outcome:
            raise CrashNow()
        return stored


@dataclass
class EngineStore:
    name: str
    repo: EngineRepository
    restart: Callable[[], EngineRepository]


def _pg_connect(url: str):
    @asynccontextmanager
    async def connect() -> AsyncIterator[object]:
        psycopg = psycopg_module()
        conn = await psycopg.AsyncConnection.connect(url, prepare_threshold=None)
        try:
            yield conn
        finally:
            await conn.close()

    return connect


async def store_action(
    repo: EngineRepository,
    request_id: UUID,
    legs: tuple[Leg, ...],
    user_id: str = USER,
    kind: RequestType = RequestType.OPEN,
) -> None:
    specs = {leg.leg_id: _spec_for_kind(kind, leg) for leg in legs}
    await repo.create_action(
        user_id,
        Action(request_id=request_id, legs=legs),
        kind,
        FINGERPRINT,
        NOW,
        specs,
    )


def _spec_for_kind(kind: RequestType, leg: Leg) -> LegSpec:
    if kind is RequestType.CLOSE:
        return OrderSpec.model_validate(
            {
                "instrument": fake_instrument(leg.exchange_code),
                "order_side": OrderSide.SELL,
                "order_type": OrderType.MARKET,
                "quantity": leg.quantity,
                "limit_price": None,
                "time_in_force": TimeInForce.IOC,
                "reduce_only": True,
                "max_slippage_bps": 50,
                "position_side": "LONG",
            }
        )
    if kind is RequestType.CANCEL:
        return CancelSpec(
            instrument=fake_instrument(leg.exchange_code),
            target_order_ref="target1",
        )
    if kind is RequestType.CANCEL_ALL:
        return CancelAllSpec(exchange_code=leg.exchange_code, instrument=None)
    if kind is RequestType.SET_LEVERAGE:
        return SetLeverageSpec(
            instrument=fake_instrument(leg.exchange_code),
            leverage=5,
            margin_mode=MarginMode.CROSS,
        )
    return OrderSpec.from_intent(
        plan_intent(quantity=leg.quantity, exchange_code=leg.exchange_code)
    )


def make_executor(
    repo: EngineRepository,
    provider: FakeProvider,
    *,
    clock: FakeClock | None = None,
    sleeper: FakeSleeper | None = None,
    config: ExecutorConfig | None = None,
    presend_checker: object | None = None,
    cancel_checker: object | None = None,
    cancel_all_checker: object | None = None,
    leverage_checker: object | None = None,
    pause_gate: PauseGate | None = None,
    open_checker: object | None = None,
) -> Executor:
    return Executor(
        repo,
        provider,
        clock or FakeClock(),
        sleeper or FakeSleeper(),
        config,
        presend_checker,  # type: ignore[arg-type]
        cancel_checker,  # type: ignore[arg-type]
        cancel_all_checker,  # type: ignore[arg-type]
        leverage_checker,  # type: ignore[arg-type]
        pause_gate=pause_gate or AllowAllGate(),
        open_checker=open_checker or AllowAllOpenChecker(),  # type: ignore[arg-type]
    )
