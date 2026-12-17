import asyncio
from decimal import Decimal

import pytest
from pydantic import SecretStr
from tests.exchanges.contract.fake_harness import FakeHarness

from pluri_api.config import Settings
from pluri_api.domain.enums import (
    ExchangeEnvironment,
    OrderSide,
    OrderStatus,
    OrderType,
    TimeInForce,
)
from pluri_api.domain.errors import ExchangeRejected
from pluri_api.domain.models import Instrument, OrderIntent
from pluri_api.exchanges.fake import FakeExchangeAdapter, FaultKind, FaultPlan, build_fake_exchange
from pluri_api.exchanges.fake.faults import SUPPORTED_KINDS, Fault
from pluri_api.exchanges.session import AdapterSession


def _session(account: str) -> AdapterSession:
    return AdapterSession(
        account_ref=account,
        exchange_code="fake",
        environment=ExchangeEnvironment.TESTNET,
        secrets={"api_key": SecretStr("test-only-secret")},
    )


def _adapter(plan: FaultPlan | None = None) -> FakeExchangeAdapter:
    options: dict[str, object] = {}
    if plan is not None:
        options["fault_plan"] = plan
    return build_fake_exchange(True, settings=Settings(environment="test"), **options)


async def _symbol(adapter: FakeExchangeAdapter) -> Instrument:
    return next(
        item
        for item in await adapter.list_instruments(_session("setup"))
        if item.canonical_symbol == "FAKE-AAA"
    )


def _intent(instrument: Instrument, client_order_id: str) -> OrderIntent:
    return OrderIntent.model_validate(
        {
            "client_order_id": client_order_id,
            "instrument": instrument,
            "order_side": OrderSide.BUY,
            "order_type": OrderType.MARKET,
            "quantity": "1",
            "limit_price": None,
            "time_in_force": TimeInForce.IOC,
            "reduce_only": False,
            "leverage": 10,
        }
    )


async def _prepare(plan: FaultPlan) -> tuple[FakeExchangeAdapter, Instrument]:
    adapter = _adapter(plan)
    instrument = await _symbol(adapter)
    adapter.set_price("FAKE-AAA", Decimal("100"))
    return adapter, instrument


@pytest.mark.parametrize("order", [("A", "B"), ("B", "A")])
async def test_account_fault_hits_only_that_account(order: tuple[str, str]) -> None:
    plan = FaultPlan()
    plan.arm("place_order", 1, FaultKind.REJECT, account_ref="B", exchange_text="bee")
    adapter, instrument = await _prepare(plan)

    async def place(account: str) -> object:
        try:
            return await adapter.place_order(
                _session(account),
                _intent(instrument, f"ord-{account}"),
            )
        except ExchangeRejected as exc:
            return exc

    first, second = await asyncio.gather(place(order[0]), place(order[1]))
    by_account = {order[0]: first, order[1]: second}
    assert getattr(by_account["A"], "status", None) is OrderStatus.FILLED
    assert isinstance(by_account["B"], ExchangeRejected)
    assert by_account["B"].exchange_text == "bee"


async def test_on_call_counts_per_account_and_globally() -> None:
    global_plan = FaultPlan()
    global_plan.arm("place_order", 1, FaultKind.REJECT, exchange_text="global")
    global_adapter, instrument = await _prepare(global_plan)
    with pytest.raises(ExchangeRejected) as global_hit:
        await global_adapter.place_order(_session("A"), _intent(instrument, "g-a"))
    assert global_hit.value.exchange_text == "global"
    second = await global_adapter.place_order(_session("B"), _intent(instrument, "g-b"))
    assert second.status is OrderStatus.FILLED

    local_plan = FaultPlan()
    local_plan.arm("place_order", 1, FaultKind.REJECT, account_ref="B", exchange_text="local")
    local_adapter, local_instrument = await _prepare(local_plan)
    first = await local_adapter.place_order(_session("A"), _intent(local_instrument, "l-a"))
    assert first.status is OrderStatus.FILLED
    with pytest.raises(ExchangeRejected) as local_hit:
        await local_adapter.place_order(_session("B"), _intent(local_instrument, "l-b"))
    assert local_hit.value.exchange_text == "local"


async def test_times_two_fires_twice_then_stops() -> None:
    plan = FaultPlan()
    plan.arm("place_order", 1, FaultKind.REJECT, times=2, exchange_text="twice")
    adapter, instrument = await _prepare(plan)
    session = _session("A")
    for client_id in ("n1", "n2"):
        with pytest.raises(ExchangeRejected) as rejected:
            await adapter.place_order(session, _intent(instrument, client_id))
        assert rejected.value.exchange_text == "twice"
    filled = await adapter.place_order(session, _intent(instrument, "n3"))
    assert filled.status is OrderStatus.FILLED
    assert plan.remaining() == []


async def test_times_none_fires_until_cleared() -> None:
    plan = FaultPlan()
    plan.arm("place_order", 1, FaultKind.REJECT, times=None, exchange_text="stuck")
    adapter, instrument = await _prepare(plan)
    session = _session("A")
    for client_id in ("p1", "p2", "p3"):
        with pytest.raises(ExchangeRejected) as rejected:
            await adapter.place_order(session, _intent(instrument, client_id))
        assert rejected.value.exchange_text == "stuck"
    assert len(plan.remaining()) == 1
    assert plan.remaining()[0].times is None
    plan.assert_all_consumed()
    plan.clear()
    filled = await adapter.place_order(session, _intent(instrument, "p4"))
    assert filled.status is OrderStatus.FILLED
    assert plan.remaining() == []


def test_duplicate_arm_raises() -> None:
    plan = FaultPlan()
    plan.arm("place_order", 1, FaultKind.REJECT, account_ref="B")
    with pytest.raises(ValueError, match="already armed"):
        plan.arm("place_order", 1, FaultKind.EXCHANGE_DOWN, account_ref="B")
    plan.arm("place_order", 1, FaultKind.REJECT)


def test_float_fill_fraction_raises() -> None:
    plan = FaultPlan()
    with pytest.raises(TypeError):
        plan.arm("place_order", 1, FaultKind.PARTIAL_FILL, fill_fraction=0.5)
    with pytest.raises(TypeError):
        Fault(FaultKind.PARTIAL_FILL, 1, fill_fraction=0.5)
    with pytest.raises(TypeError):
        Fault(FaultKind.DELAY, 1, delay_seconds=1.5)


def test_fill_fraction_zero_and_one_raise() -> None:
    plan = FaultPlan()
    for fraction in (Decimal("0"), Decimal("1")):
        with pytest.raises(ValueError, match="fill_fraction"):
            plan.arm("place_order", 1, FaultKind.PARTIAL_FILL, fill_fraction=fraction)
        with pytest.raises(ValueError, match="fill_fraction"):
            Fault(FaultKind.PARTIAL_FILL, 1, fill_fraction=fraction)


def test_unknown_operation_lists_valid_names() -> None:
    plan = FaultPlan()
    with pytest.raises(ValueError, match="unknown operation") as caught:
        plan.arm("not-an-operation", 1, FaultKind.DELAY)
    text = str(caught.value)
    for name in SUPPORTED_KINDS:
        assert name in text


def test_unsupported_kind_raises() -> None:
    plan = FaultPlan()
    with pytest.raises(ValueError, match="ping") as caught:
        plan.arm("ping", 1, FaultKind.PARTIAL_FILL)
    assert "PARTIAL_FILL" in str(caught.value)


def test_clear_one_operation_leaves_the_others() -> None:
    plan = FaultPlan()
    plan.arm("ping", 1, FaultKind.DELAY)
    plan.arm("place_order", 1, FaultKind.REJECT)
    plan.arm("cancel_order", 1, FaultKind.EXCHANGE_DOWN, account_ref="B")
    plan.clear("ping")
    left = {(fault.kind, fault.account_ref) for fault in plan.remaining()}
    assert left == {(FaultKind.REJECT, None), (FaultKind.EXCHANGE_DOWN, "B")}


def test_remaining_and_assert_all_consumed_ignore_persistent_faults() -> None:
    plan = FaultPlan()
    plan.arm("ping", 1, FaultKind.DELAY, times=None)
    plan.arm("place_order", 2, FaultKind.REJECT)
    assert [fault.kind for fault in plan.remaining()] == [FaultKind.DELAY, FaultKind.REJECT]
    with pytest.raises(AssertionError, match="place_order") as caught:
        plan.assert_all_consumed()
    assert "ping" not in str(caught.value)
    plan.take("place_order", "A")
    plan.take("place_order", "B")
    plan.assert_all_consumed()
    assert [fault.times for fault in plan.remaining()] == [None]
    plan.clear("ping")
    assert plan.remaining() == []
    plan.assert_all_consumed()


def test_count_tracks_global_and_account_attempts() -> None:
    plan = FaultPlan()
    assert plan.count("ping") == 0
    assert plan.count("ping", "A") == 0
    plan.take("ping", "A")
    assert plan.count("ping") == 1
    assert plan.count("ping", "A") == 1
    assert plan.count("ping", "B") == 0
    plan.take("ping", "B")
    assert plan.count("ping") == 2
    assert plan.count("ping", "A") == 1
    assert plan.count("ping", "B") == 1


def test_supported_kinds_follows_the_table() -> None:
    plan = FaultPlan()
    every = frozenset(kind for kinds in SUPPORTED_KINDS.values() for kind in kinds)
    assert plan.supported_kinds() == every
    assert plan.supported_kinds("ping") == SUPPORTED_KINDS["ping"]
    assert FaultKind.STALE_LOOKUP in plan.supported_kinds("get_order_by_client_id")
    assert FaultKind.STALE_LOOKUP in plan.supported_kinds("get_order_by_venue_id")
    assert FaultKind.STALE_LOOKUP not in plan.supported_kinds("ping")
    assert plan.supported_kinds("not-an-operation") == frozenset()


async def test_delay_blocks_until_release_and_cancel_clears_the_wait() -> None:
    harness = FakeHarness()
    adapter = harness.make_adapter()
    session = _session("acct-1")
    injector = harness.fault_injector
    injector.arm_delay("ping", Decimal("5"))
    task = asyncio.create_task(adapter.ping(session))
    await injector.wait_until_delay_started("ping")
    assert harness.delays_waiting == 1
    await asyncio.sleep(0)
    assert task.done() is False
    injector.release_delays()
    await task
    assert harness.delays_waiting == 0

    adapter = harness.make_adapter()
    injector.arm_delay("ping", Decimal("5"))
    waiting = asyncio.create_task(adapter.ping(session))
    await injector.wait_until_delay_started("ping")
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert harness.delays_waiting == 0
