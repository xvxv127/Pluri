"""Fakes for recovery tests. SIMULATED. Not a real exchange."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from uuid import UUID

from pydantic import SecretStr
from tests.engine.executor_support import (
    NOW,
    USER,
    FakeClock,
    FakeSleeper,
    fake_instrument,
    pending_exec_leg,
    plan_intent,
    store_action,
)

from pluri_api.config import Settings
from pluri_api.domain.enums import ExchangeEnvironment, OrderStatus
from pluri_api.domain.ids import derive_client_order_id
from pluri_api.domain.models import ExchangeOrder, Instrument
from pluri_api.engine.models import AdapterUnclear, AttemptStarted, Leg
from pluri_api.engine.recovery import LookupAdapter, RecoveryConfig, RecoveryJob
from pluri_api.engine.repository import EngineRepository
from pluri_api.exchanges.fake import FakeExchangeAdapter, build_fake_exchange
from pluri_api.exchanges.session import AdapterSession

REQUEST = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
LEG = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
LEG2 = UUID("cccccccc-cccc-cccc-cccc-cccccccccccc")
NOT_BEFORE = NOW + 1_000
CONCLUSIVE = NOW + 2_000
READY = CONCLUSIVE
AFTER_GRACE = NOT_BEFORE + 30_000


def make_lookup_order(
    *,
    client_order_id: str,
    status: OrderStatus,
    filled: Decimal,
    exchange_order_id: str | None = "oid-1",
    quantity: Decimal = Decimal("1"),
) -> ExchangeOrder:
    intent = plan_intent(client_order_id=client_order_id, quantity=quantity)
    return ExchangeOrder.model_validate(
        {
            "exchange_order_id": exchange_order_id,
            "client_order_id": client_order_id,
            "instrument_symbol": intent.instrument.canonical_symbol,
            "order_side": intent.order_side,
            "order_type": intent.order_type,
            "reduce_only": intent.reduce_only,
            "limit_price": intent.limit_price,
            "time_in_force": intent.time_in_force,
            "status": status,
            "quantity": quantity,
            "filled_quantity": filled,
            "raw_status": status.value,
        }
    )


@dataclass
class ScriptedLookup:
    """SIMULATED lookup adapter. place_order and cancel raise if touched."""

    result: ExchangeOrder | None = None
    error: BaseException | None = None
    queue: list[ExchangeOrder | None | BaseException] = field(default_factory=list)
    lookups: list[str] = field(default_factory=list)
    delay_s: float = 0
    hang: bool = False

    async def get_order_by_client_id(
        self,
        session: AdapterSession,
        instrument: Instrument,
        client_order_id: str,
    ) -> ExchangeOrder | None:
        del session, instrument
        self.lookups.append(client_order_id)
        if self.hang:
            await asyncio.sleep(60)
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        if self.queue:
            item = self.queue.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item
        if self.error is not None:
            raise self.error
        return self.result

    async def place_order(self, *args: object, **kwargs: object) -> ExchangeOrder:
        raise AssertionError("recovery must not send")

    async def cancel_order(self, *args: object, **kwargs: object) -> ExchangeOrder:
        raise AssertionError("recovery must not cancel")


class LookupOnlyAdapter:
    """SIMULATED wrapper. Forwards lookup only. Send and cancel raise."""

    def __init__(self, inner: FakeExchangeAdapter) -> None:
        self.inner = inner
        self.lookups = 0

    async def get_order_by_client_id(
        self,
        session: AdapterSession,
        instrument: Instrument,
        client_order_id: str,
    ) -> ExchangeOrder | None:
        self.lookups += 1
        return await self.inner.get_order_by_client_id(session, instrument, client_order_id)

    async def place_order(self, *args: object, **kwargs: object) -> ExchangeOrder:
        raise AssertionError("recovery must not send")

    async def cancel_order(self, *args: object, **kwargs: object) -> ExchangeOrder:
        raise AssertionError("recovery must not cancel")


class LookupProvider:
    """SIMULATED session provider. Credentials never leave this fake."""

    def __init__(
        self,
        adapter: LookupAdapter,
        *,
        fail: bool = False,
        session_account: str | None = None,
        expected_user: str | None = None,
        expected_account: str | None = None,
    ) -> None:
        self.adapter = adapter
        self.fail = fail
        self.session_account = session_account
        self.expected_user = expected_user
        self.expected_account = expected_account
        self.opened: list[tuple[str, str, str]] = []

    @asynccontextmanager
    async def open(
        self, user_id: str, account_ref: str, exchange_code: str
    ) -> AsyncIterator[tuple[LookupAdapter, AdapterSession]]:
        self.opened.append((user_id, account_ref, exchange_code))
        if self.expected_user is not None:
            assert user_id == self.expected_user
        if self.expected_account is not None:
            assert account_ref == self.expected_account
        if self.fail:
            raise RuntimeError("provider down")
        session = AdapterSession(
            account_ref=self.session_account or account_ref,
            exchange_code=exchange_code,
            environment=ExchangeEnvironment.TESTNET,
            secrets={"api_key": SecretStr("test-only-secret")},
        )
        yield self.adapter, session


def make_job(
    repo: EngineRepository,
    provider: LookupProvider,
    *,
    clock: FakeClock | None = None,
    sleeper: FakeSleeper | None = None,
    config: RecoveryConfig | None = None,
) -> RecoveryJob:
    used_clock = clock or FakeClock(READY)
    return RecoveryJob(
        repo,
        provider,
        used_clock,
        sleeper or FakeSleeper(used_clock),
        config,
    )


async def seed_pending(
    repo: EngineRepository,
    *,
    request_id: UUID = REQUEST,
    leg_id: UUID = LEG,
    user_id: str = USER,
    account_ref: str = "acct-1",
) -> Leg:
    leg = pending_exec_leg(
        request_id=request_id, leg_id=leg_id, account_ref=account_ref
    )
    await store_action(repo, request_id, (leg,), user_id=user_id)
    return leg


async def seed_sending(
    repo: EngineRepository,
    *,
    request_id: UUID = REQUEST,
    leg_id: UUID = LEG,
    user_id: str = USER,
    account_ref: str = "acct-1",
    not_before: int = NOT_BEFORE,
) -> Leg:
    await seed_pending(
        repo,
        request_id=request_id,
        leg_id=leg_id,
        user_id=user_id,
        account_ref=account_ref,
    )
    return await repo.apply_event(
        leg_id,
        AttemptStarted(
            sequence=1,
            attempt_no=1,
            not_before_lookup_ms=not_before,
            claim_id="claim1",
        ),
        NOW,
    )


async def seed_unclear(
    repo: EngineRepository,
    *,
    request_id: UUID = REQUEST,
    leg_id: UUID = LEG,
    user_id: str = USER,
    account_ref: str = "acct-1",
    not_before: int = NOT_BEFORE,
    conclusive: int = CONCLUSIVE,
) -> Leg:
    started = await seed_sending(
        repo,
        request_id=request_id,
        leg_id=leg_id,
        user_id=user_id,
        account_ref=account_ref,
        not_before=not_before,
    )
    return await repo.apply_event(
        started.leg_id,
        AdapterUnclear(
            sequence=2, attempt_no=1, conclusive_after_ms=conclusive
        ),
        NOW,
    )


def client_id_for(leg: Leg) -> str:
    return derive_client_order_id(leg.request_id, leg.leg_id, 1)


def fake_exchange() -> FakeExchangeAdapter:
    adapter = build_fake_exchange(True, settings=Settings(environment="test"))
    adapter.set_price("FAKE-AAA", Decimal("100"), Decimal("0"))
    return adapter


def lookup_protocol_has_no_place_order() -> bool:
    return "place_order" not in LookupAdapter.__dict__ and not hasattr(
        LookupAdapter, "place_order"
    )


def protocol_methods() -> set[str]:
    return {
        name
        for name, value in inspect.getmembers(LookupAdapter)
        if inspect.isfunction(value) or inspect.ismethod(value)
    }


# Keep the instrument helper imported so tests can reuse it.
_ = fake_instrument
