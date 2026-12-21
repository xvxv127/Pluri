"""Account-cap serialization and resting-order refusals. SIMULATED fakes only."""

from __future__ import annotations

import asyncio
import logging
from decimal import Decimal
from uuid import UUID

from tests.engine.executor_support import (
    USER,
    FakeProvider,
    fake_instrument,
    make_executor,
    pending_exec_leg,
    store_action,
)
from tests.engine.recovery_support import LEG, REQUEST

from pluri_api.domain.enums import (
    OrderSide,
    OrderStatus,
    OrderType,
    TimeInForce,
)
from pluri_api.domain.models import ExchangeOrder, Instrument, OrderIntent, Position
from pluri_api.engine.enums import LegStatus
from pluri_api.engine.executor import ExecutorConfig, ResultCode
from pluri_api.engine.guardrails import (
    ACCOUNT_EXPOSURE_TOO_LARGE,
    GuardrailConfig,
    GuardrailPreflightChecker,
    GuardrailPreSendChecker,
    ReferencePrices,
)
from pluri_api.engine.presend import CHECK_FAILED
from pluri_api.engine.serialization import event_from_payload
from pluri_api.exchanges.session import AdapterSession

LEG2 = UUID("cccccccc-cccc-cccc-cccc-cccccccccccc")
REQUEST2 = UUID("ffffffff-ffff-ffff-ffff-ffffffffffff")
_NOW = 1_000.0
_PRICE = Decimal("100")
_CAP = GuardrailConfig(
    max_order_notional_usd=Decimal("50000"),
    max_account_notional_usd=Decimal("50000"),
)


class _Clock:
    def __call__(self) -> float:
        return _NOW


class _Prices:
    async def prices_for(self, instrument: Instrument) -> ReferencePrices:
        del instrument
        return ReferencePrices(_PRICE, _PRICE, _NOW)


class CapAdapter:
    """SIMULATED adapter. Resting OPEN orders stay visible to the guard."""

    def __init__(self) -> None:
        self.calls: list[OrderIntent] = []
        self.open_orders: list[ExchangeOrder] = []
        self.fail_orders = False
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.hold = False

    async def place_order(self, session: AdapterSession, intent: OrderIntent) -> ExchangeOrder:
        del session
        self.calls.append(intent)
        self.started.set()
        if self.hold:
            await self.release.wait()
        order = ExchangeOrder.model_validate(
            {
                "exchange_order_id": "oid-cap",
                "client_order_id": intent.client_order_id,
                "instrument_symbol": intent.instrument.canonical_symbol,
                "order_side": intent.order_side,
                "order_type": intent.order_type,
                "reduce_only": intent.reduce_only,
                "limit_price": intent.limit_price,
                "time_in_force": intent.time_in_force,
                "status": OrderStatus.OPEN,
                "quantity": intent.quantity,
                "filled_quantity": Decimal("0"),
                "raw_status": "OPEN",
            }
        )
        self.open_orders.append(order)
        return order

    async def get_positions(self, session: AdapterSession) -> list[Position]:
        del session
        return []

    async def get_open_orders(self, session: AdapterSession) -> list[ExchangeOrder]:
        del session
        if self.fail_orders:
            raise RuntimeError("open orders unavailable")
        return list(self.open_orders)

    async def list_instruments(self, session: AdapterSession) -> list[Instrument]:
        del session
        return [fake_instrument()]


def _intent(quantity: Decimal, account_instrument: Instrument | None = None) -> OrderIntent:
    return OrderIntent.model_validate(
        {
            "client_order_id": "planid",
            "instrument": account_instrument or fake_instrument(),
            "order_side": OrderSide.BUY,
            "order_type": OrderType.LIMIT,
            "quantity": quantity,
            "limit_price": _PRICE,
            "time_in_force": TimeInForce.GTC,
            "reduce_only": False,
        }
    )


def _checker(repo, adapter: CapAdapter) -> GuardrailPreSendChecker:
    return GuardrailPreSendChecker(
        GuardrailPreflightChecker(
            _Prices(),
            adapter,
            _CAP,
            _Clock(),
            open_orders=adapter,
            instruments=adapter,
            inflight=repo,
        )
    )


async def _store(repo, request_id: UUID, leg_id: UUID, quantity: Decimal, account: str) -> None:
    await store_action(
        repo,
        request_id,
        (
            pending_exec_leg(
                request_id=request_id,
                leg_id=leg_id,
                quantity=quantity,
                account_ref=account,
            ),
        ),
    )


async def _assert_unpriceable_sends_nothing(engine_store, adapter: CapAdapter) -> None:
    repo = engine_store.repo
    await _store(repo, REQUEST, LEG, Decimal("1"), "acct-1")
    executor = make_executor(
        repo, FakeProvider(default=adapter), open_checker=_checker(repo, adapter)
    )
    report = await executor.send_leg(USER, LEG, {LEG: _intent(Decimal("1"))})
    assert report.result is ResultCode.CHECK_UNAVAILABLE
    assert adapter.calls == []
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.PENDING
    events = await repo.list_events(USER, LEG)
    assert events == []
    assert len(executor._account_locks) == 0


async def test_unreadable_open_orders_send_nothing(engine_store) -> None:
    adapter = CapAdapter()
    adapter.fail_orders = True
    await _assert_unpriceable_sends_nothing(engine_store, adapter)


async def test_resting_order_without_limit_price_sends_nothing(engine_store) -> None:
    adapter = CapAdapter()
    adapter.open_orders.append(
        ExchangeOrder.model_validate(
            {
                "exchange_order_id": "oid-rest",
                "client_order_id": "resting1",
                "instrument_symbol": fake_instrument().canonical_symbol,
                "order_side": OrderSide.BUY,
                "order_type": OrderType.MARKET,
                "reduce_only": False,
                "limit_price": None,
                "time_in_force": TimeInForce.IOC,
                "status": OrderStatus.OPEN,
                "quantity": Decimal("1"),
                "filled_quantity": Decimal("0"),
                "raw_status": "OPEN",
            }
        )
    )
    await _assert_unpriceable_sends_nothing(engine_store, adapter)


async def test_unknown_resting_instrument_sends_nothing(engine_store) -> None:
    adapter = CapAdapter()
    adapter.open_orders.append(
        ExchangeOrder.model_validate(
            {
                "exchange_order_id": "oid-rest",
                "client_order_id": "resting1",
                "instrument_symbol": "NOPE",
                "order_side": OrderSide.BUY,
                "order_type": OrderType.LIMIT,
                "reduce_only": False,
                "limit_price": Decimal("100"),
                "time_in_force": TimeInForce.GTC,
                "status": OrderStatus.OPEN,
                "quantity": Decimal("1"),
                "filled_quantity": Decimal("0"),
                "raw_status": "OPEN",
            }
        )
    )
    await _assert_unpriceable_sends_nothing(engine_store, adapter)


async def test_same_account_concurrent_sends_allow_only_one(engine_store) -> None:
    repo = engine_store.repo
    quantity = Decimal("300")
    for index in range(50):
        request_a = UUID(int=10_000 + index * 2)
        request_b = UUID(int=10_001 + index * 2)
        leg_a = UUID(int=20_000 + index * 2)
        leg_b = UUID(int=20_001 + index * 2)
        account = f"acct-{index}"
        await _store(repo, request_a, leg_a, quantity, account)
        await _store(repo, request_b, leg_b, quantity, account)
        adapter = CapAdapter()
        executor = make_executor(
            repo, FakeProvider(default=adapter), open_checker=_checker(repo, adapter)
        )
        first, second = await asyncio.gather(
            executor.send_leg(USER, leg_a, {leg_a: _intent(quantity)}),
            executor.send_leg(USER, leg_b, {leg_b: _intent(quantity)}),
        )
        results = {first.result, second.result}
        assert ResultCode.SENT_RECORDED in results
        assert ResultCode.PRESEND_REFUSED in results
        refused = first if first.result is ResultCode.PRESEND_REFUSED else second
        events = await repo.list_events(USER, refused.leg.leg_id)
        assert event_from_payload(events[0].payload).reason == ACCOUNT_EXPOSURE_TOO_LARGE
        assert len(adapter.calls) == 1
        assert len(executor._account_locks) == 0


async def test_different_accounts_overlap_and_both_send(engine_store) -> None:
    repo = engine_store.repo
    await _store(repo, REQUEST, LEG, Decimal("1"), "acct-1")
    await _store(repo, REQUEST2, LEG2, Decimal("1"), "acct-2")
    first = CapAdapter()
    second = CapAdapter()
    first.hold = True
    second.hold = True
    executor = make_executor(
        repo,
        FakeProvider(adapters={"acct-1": first, "acct-2": second}),
        open_checker=_checker(repo, first),
    )
    # The guard reads one adapter's order list. Give both adapters the same
    # empty book by using per-account checkers through a routing fake.
    executor._open_checker = _RoutingChecker(repo, {"acct-1": first, "acct-2": second})
    task1 = asyncio.create_task(executor.send_leg(USER, LEG, {LEG: _intent(Decimal("1"))}))
    task2 = asyncio.create_task(executor.send_leg(USER, LEG2, {LEG2: _intent(Decimal("1"))}))
    await asyncio.wait_for(first.started.wait(), timeout=2)
    await asyncio.wait_for(second.started.wait(), timeout=2)
    assert not task1.done()
    assert not task2.done()
    first.release.set()
    second.release.set()
    report1, report2 = await asyncio.gather(task1, task2)
    assert report1.result is ResultCode.SENT_RECORDED
    assert report2.result is ResultCode.SENT_RECORDED
    assert len(executor._account_locks) == 0


class _RoutingChecker:
    def __init__(self, repo, adapters: dict[str, CapAdapter]) -> None:
        self._repo = repo
        self._adapters = adapters

    async def check(self, leg, spec, session, adapter):
        used = self._adapters[session.account_ref]
        return await _checker(self._repo, used).check(leg, spec, session, adapter)


async def test_lock_timeout_and_cancelled_waiter(engine_store) -> None:
    repo = engine_store.repo
    await _store(repo, REQUEST, LEG, Decimal("1"), "acct-1")
    await _store(repo, REQUEST2, LEG2, Decimal("1"), "acct-1")
    adapter = CapAdapter()
    adapter.hold = True
    executor = make_executor(
        repo,
        FakeProvider(default=adapter),
        config=ExecutorConfig(account_lock_timeout_s=0.05),
        open_checker=_checker(repo, adapter),
    )
    first = asyncio.create_task(executor.send_leg(USER, LEG, {LEG: _intent(Decimal("1"))}))
    await asyncio.wait_for(adapter.started.wait(), timeout=2)
    timed = await executor.send_leg(USER, LEG2, {LEG2: _intent(Decimal("1"))})
    assert timed.result is ResultCode.CHECK_UNAVAILABLE
    assert (await repo.get_leg(USER, LEG2)).status is LegStatus.PENDING
    waiter = asyncio.create_task(executor.send_leg(USER, LEG2, {LEG2: _intent(Decimal("1"))}))
    await asyncio.sleep(0.01)
    waiter.cancel()
    try:
        await waiter
    except asyncio.CancelledError:
        pass
    adapter.release.set()
    done = await first
    assert done.result is ResultCode.SENT_RECORDED
    adapter.hold = False
    later = await executor.send_leg(USER, LEG2, {LEG2: _intent(Decimal("1"))})
    assert later.result is ResultCode.SENT_RECORDED
    assert len(adapter.calls) == 2
    assert len(executor._account_locks) == 0


async def test_account_cap_logs_omit_prices_sizes_ids_and_accounts(
    engine_store, caplog
) -> None:
    repo = engine_store.repo
    await _store(repo, REQUEST, LEG, Decimal("7"), "acct-secret")
    adapter = CapAdapter()
    adapter.fail_orders = True
    executor = make_executor(
        repo, FakeProvider(default=adapter), open_checker=_checker(repo, adapter)
    )
    with caplog.at_level(logging.INFO):
        await executor.send_leg(USER, LEG, {LEG: _intent(Decimal("7"))})
    text = caplog.text
    assert USER not in text
    assert "acct-secret" not in text
    assert str(REQUEST) not in text
    assert "planid" not in text
    assert "100" not in text
    assert "7" not in text
    assert CHECK_FAILED in text or ResultCode.CHECK_UNAVAILABLE.value in text
