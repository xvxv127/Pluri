"""Adapter contract suite. Parametrized by harness so another venue can reuse it."""

import asyncio
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from pydantic import BaseModel
from tests.exchanges.contract.fake_harness import FakeHarness, secret_text

from pluri_api.domain.enums import (
    ConnectionEventKind,
    MarginMode,
    MarketOrderStyle,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionMode,
    PositionSide,
    TimeInForce,
)
from pluri_api.domain.errors import (
    AuthFailed,
    ExchangeDown,
    ExchangeRejected,
    RateLimited,
    TradingError,
    UnknownOutcome,
    ValidationFailed,
)
from pluri_api.domain.models import Instrument, OrderIntent
from pluri_api.exchanges.base import ExchangeAdapter
from pluri_api.exchanges.events import ConnectionEvent, FillEvent, OrderUpdate
from pluri_api.exchanges.session import AdapterSession

SINCE = datetime(2020, 1, 1, tzinfo=UTC)

# Add a harness here to run this whole suite against another adapter.
HARNESSES: list[tuple[str, object]] = [
    ("fake", lambda: FakeHarness(PositionMode.ONE_WAY)),
    ("fake-hedge", lambda: FakeHarness(PositionMode.HEDGE)),
]


@pytest.fixture(params=HARNESSES, ids=[name for name, _build in HARNESSES])
def harness(request: pytest.FixtureRequest) -> FakeHarness:
    _name, build = request.param
    return build()


@pytest.fixture(autouse=True)
def _skip_when_faults_are_unavailable(request: pytest.FixtureRequest, harness: FakeHarness) -> None:
    marked = request.node.get_closest_marker("needs_faults") is not None
    if marked and harness.fault_injector is None:
        pytest.skip("this adapter cannot simulate faults")


def _instrument(harness: FakeHarness) -> Instrument:
    tradable = [item for item in harness.instruments() if item.api_tradable]
    assert tradable, "the harness must offer a tradable instrument"
    return tradable[0]


def _ready(
    harness: FakeHarness,
    account: str = "acct-1",
) -> tuple[ExchangeAdapter, AdapterSession, Instrument]:
    adapter = harness.make_adapter()
    instrument = _instrument(harness)
    harness.set_market(instrument.canonical_symbol, Decimal("100"), Decimal("0"))
    return adapter, harness.make_session(account), instrument


def _intent(instrument: Instrument, client_order_id: str, **overrides: object) -> OrderIntent:
    payload: dict[str, object] = {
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
    payload.update(overrides)
    return OrderIntent.model_validate(payload)


def _close_side(adapter: ExchangeAdapter) -> PositionSide | None:
    if PositionMode.HEDGE in adapter.capabilities.position_modes:
        return PositionSide.LONG
    return None


def _reject_floats(value: object, path: str) -> None:
    if isinstance(value, float):
        raise AssertionError(f"float at {path}")
    if isinstance(value, BaseModel):
        for name in type(value).model_fields:
            _reject_floats(getattr(value, name), f"{path}.{name}")
        return
    if isinstance(value, dict):
        for key, item in value.items():
            _reject_floats(item, f"{path}.{key}")
        return
    if isinstance(value, (list, tuple, set, frozenset)):
        for index, item in enumerate(value):
            _reject_floats(item, f"{path}[{index}]")


async def _call(
    adapter: ExchangeAdapter,
    session: AdapterSession,
    instrument: Instrument,
    operation: str,
) -> None:
    if operation == "validate_credentials":
        await adapter.validate_credentials(session)
    elif operation == "ping":
        await adapter.ping(session)
    elif operation == "list_instruments":
        await adapter.list_instruments(session)
    elif operation == "get_balances":
        await adapter.get_balances(session)
    elif operation == "get_positions":
        await adapter.get_positions(session)
    elif operation == "get_open_orders":
        await adapter.get_open_orders(session)
    elif operation == "get_order_by_client_id":
        await adapter.get_order_by_client_id(session, instrument, "missing")
    elif operation == "get_fills":
        await adapter.get_fills(session, SINCE)
    elif operation == "get_funding_payments":
        await adapter.get_funding_payments(session, SINCE)
    elif operation == "place_order":
        await adapter.place_order(session, _intent(instrument, "faulted"))
    elif operation == "cancel_order":
        await adapter.cancel_order(session, instrument, "missing")
    elif operation == "cancel_all":
        await adapter.cancel_all(session, instrument)
    elif operation == "close_position":
        await adapter.place_order(session, _intent(instrument, "open-for-close"))
        await adapter.close_position(session, instrument, None, "close-fault", _close_side(adapter))
    elif operation == "set_leverage":
        await adapter.set_leverage(session, instrument, 2, MarginMode.CROSS)
    elif operation == "set_tp_sl":
        await adapter.set_tp_sl(session, instrument, Decimal("120"), Decimal("80"))
    else:
        raise AssertionError(operation)


async def test_exchange_code_and_capabilities_are_consistent(harness: FakeHarness) -> None:
    """exchange_code is lowercase and matches capabilities.exchange_code;
    capabilities are internally consistent; can_close_positions is True
    for any adapter that is used for trading.
    """
    adapter = harness.make_adapter()
    caps = adapter.capabilities
    assert adapter.exchange_code == adapter.exchange_code.lower()
    assert adapter.exchange_code == caps.exchange_code
    assert caps.can_close_positions is True
    has_alo = TimeInForce.ALO in caps.supported_time_in_force
    assert caps.supports_post_only is has_alo
    if caps.supports_order_lookup_by_client_id:
        assert caps.supports_client_order_id is True
    if caps.market_order_style is MarketOrderStyle.IOC_LIMIT_WITH_SLIPPAGE:
        assert OrderType.LIMIT in caps.supported_order_types
    if caps.supports_leverage_per_side:
        assert PositionMode.HEDGE in caps.position_modes


async def test_secrets_never_appear_in_session_or_credential_results(harness: FakeHarness) -> None:
    """validate_credentials returns external_account_ref and never includes
    secrets in any field; AdapterSession repr, str, model_dump and JSON
    never reveal secrets; error messages from failed calls never contain
    the session secrets.
    """
    adapter, session, _instrument_row = _ready(harness)
    secret = secret_text()
    assert secret not in repr(session)
    assert secret not in str(session)
    assert secret not in str(session.model_dump())
    assert secret not in session.model_dump_json()
    check = await adapter.validate_credentials(session)
    assert check.external_account_ref
    visible = " ".join(
        [
            repr(check),
            str(check),
            check.model_dump_json(),
            str(check.model_dump()),
        ]
    )
    assert secret not in visible


@pytest.mark.needs_faults
async def test_auth_failure_does_not_reveal_secrets(harness: FakeHarness) -> None:
    """validate_credentials returns external_account_ref and never includes
    secrets in any field; AdapterSession repr, str, model_dump and JSON
    never reveal secrets; error messages from failed calls never contain
    the session secrets (arm an auth failure and check the message and repr).
    """
    adapter, session, _instrument_row = _ready(harness)
    harness.fault_injector.arm_auth_failure("ping")
    with pytest.raises(AuthFailed) as caught:
        await adapter.ping(session)
    secret = secret_text()
    assert secret not in str(caught.value)
    assert secret not in repr(caught.value)


@pytest.mark.needs_faults
async def test_public_methods_raise_only_trading_errors(harness: FakeHarness) -> None:
    """Every public method raises only TradingError subclasses (arm each fault
    kind that the harness supports and check the exception type;
    asyncio.CancelledError must propagate unchanged).
    """
    injector = harness.fault_injector
    kinds = [
        ("arm_reject", ExchangeRejected, "REJECT"),
        ("arm_rate_limit", RateLimited, "RATE_LIMITED"),
        ("arm_timeout_before_send", UnknownOutcome, "TIMEOUT_BEFORE_SEND"),
        ("arm_timeout_after_send", UnknownOutcome, "TIMEOUT_AFTER_SEND"),
        ("arm_auth_failure", AuthFailed, "AUTH_FAILED"),
        ("arm_exchange_down", ExchangeDown, "EXCHANGE_DOWN"),
    ]
    for method_name, expected, kind in kinds:
        if kind not in injector.supported_kinds():
            continue
        adapter, session, instrument = _ready(harness)
        getattr(injector, method_name)("place_order")
        with pytest.raises(expected):
            await adapter.place_order(session, _intent(instrument, "faulted"))
    operations = [
        "validate_credentials",
        "ping",
        "list_instruments",
        "get_balances",
        "get_positions",
        "get_open_orders",
        "get_order_by_client_id",
        "get_fills",
        "get_funding_payments",
        "place_order",
        "cancel_order",
        "cancel_all",
        "close_position",
        "set_leverage",
        "set_tp_sl",
    ]
    for operation in operations:
        adapter, session, instrument = _ready(harness)
        injector.arm_reject(operation)
        with pytest.raises(TradingError):
            await _call(adapter, session, instrument, operation)


@pytest.mark.needs_faults
async def test_cancelled_place_order_is_not_swallowed(harness: FakeHarness) -> None:
    """Every public method raises only TradingError subclasses;
    asyncio.CancelledError must propagate unchanged: cancel a task that is
    awaiting a delayed place_order and assert the cancellation is not
    swallowed or converted.
    """
    adapter, session, instrument = _ready(harness)
    harness.fault_injector.arm_delay("place_order", Decimal("30"))
    task = asyncio.create_task(adapter.place_order(session, _intent(instrument, "slow")))
    for _ in range(10):
        await asyncio.sleep(0)
        if harness.delay_started:
            break
    assert harness.delay_started
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_place_order_keeps_a_single_order_for_one_client_id(harness: FakeHarness) -> None:
    """place_order: a valid order returns an ExchangeOrder with the same
    client_order_id; the same client_order_id with the same parameters
    returns the same order and creates exactly one order and one set of
    fills; the same client_order_id with different parameters is rejected;
    a rejected or invalid order leaves no order behind.
    """
    adapter, session, instrument = _ready(harness)
    intent = _intent(instrument, "same")
    first = await adapter.place_order(session, intent)
    assert first.client_order_id == "same"
    second = await adapter.place_order(session, intent)
    assert second.exchange_order_id == first.exchange_order_id
    fills = [
        fill
        for fill in await adapter.get_fills(session, SINCE)
        if fill.client_order_id == "same"
    ]
    assert len(fills) == 1
    with pytest.raises(TradingError):
        await adapter.place_order(
            session,
            _intent(instrument, "same", order_side=OrderSide.SELL),
        )
    fills_after = [
        fill
        for fill in await adapter.get_fills(session, SINCE)
        if fill.client_order_id == "same"
    ]
    assert len(fills_after) == 1
    with pytest.raises(TradingError):
        await adapter.place_order(session, _intent(instrument, "bad-lot", quantity="0.0015"))
    assert await adapter.get_order_by_client_id(session, instrument, "bad-lot") is None


@pytest.mark.needs_faults
async def test_rejected_order_leaves_nothing(harness: FakeHarness) -> None:
    """place_order: a rejected or invalid order leaves no order behind."""
    adapter, session, instrument = _ready(harness)
    harness.fault_injector.arm_reject("place_order")
    with pytest.raises(TradingError):
        await adapter.place_order(session, _intent(instrument, "nope"))
    assert await adapter.get_order_by_client_id(session, instrument, "nope") is None


@pytest.mark.needs_faults
async def test_unknown_outcomes_are_not_retried(harness: FakeHarness) -> None:
    """Unknown outcomes: a timeout after send raises UnknownOutcome, then
    get_order_by_client_id finds the order and retrying with the same id
    creates no duplicate; a timeout before send raises UnknownOutcome and
    the lookup returns None (confirmed absent); never retry internally:
    the injected call counter shows exactly one attempt per call.
    """
    adapter, session, instrument = _ready(harness)
    intent = _intent(instrument, "after")
    harness.fault_injector.arm_timeout_after_send("place_order")
    with pytest.raises(UnknownOutcome):
        await adapter.place_order(session, intent)
    assert harness.fault_injector.call_count("place_order") == 1
    found = await adapter.get_order_by_client_id(session, instrument, "after")
    assert found is not None
    again = await adapter.place_order(session, intent)
    assert again.exchange_order_id == found.exchange_order_id
    assert harness.fault_injector.call_count("place_order") == 1
    after_fills = [
        fill
        for fill in await adapter.get_fills(session, SINCE)
        if fill.client_order_id == "after"
    ]
    assert len(after_fills) == 1

    quiet, quiet_session, quiet_instrument = _ready(harness)
    harness.fault_injector.arm_timeout_before_send("place_order")
    with pytest.raises(UnknownOutcome):
        await quiet.place_order(quiet_session, _intent(quiet_instrument, "before"))
    assert harness.fault_injector.call_count("place_order") == 1
    assert await quiet.get_order_by_client_id(quiet_session, quiet_instrument, "before") is None


async def test_missing_order_lookup_returns_none(harness: FakeHarness) -> None:
    """get_order_by_client_id returns None only for an order that never existed."""
    adapter, session, instrument = _ready(harness)
    await adapter.place_order(session, _intent(instrument, "live"))
    assert await adapter.get_order_by_client_id(session, instrument, "live") is not None
    assert await adapter.get_order_by_client_id(session, instrument, "never") is None


@pytest.mark.needs_faults
async def test_stale_lookup_none_must_be_rechecked(harness: FakeHarness) -> None:
    """get_order_by_client_id returns None only for an order that never
    existed; with a stale lookup armed the engine-facing contract still
    allows None, so callers must re-check before concluding an order is absent.
    """
    adapter, session, instrument = _ready(harness)
    await adapter.place_order(session, _intent(instrument, "hidden"))
    harness.fault_injector.arm_stale_lookup(2)
    assert await adapter.get_order_by_client_id(session, instrument, "hidden") is None
    assert await adapter.get_order_by_client_id(session, instrument, "hidden") is None
    found = await adapter.get_order_by_client_id(session, instrument, "hidden")
    assert found is not None
    assert found.client_order_id == "hidden"


async def test_cancel_of_a_terminal_order_returns_its_final_state(harness: FakeHarness) -> None:
    """cancel_order on an already terminal order returns its final state without raising."""
    adapter, session, instrument = _ready(harness)
    filled = await adapter.place_order(session, _intent(instrument, "done"))
    assert filled.status is OrderStatus.FILLED
    cancelled = await adapter.cancel_order(session, instrument, "done")
    assert cancelled.status is OrderStatus.FILLED
    assert cancelled.client_order_id == "done"


async def test_cancel_all_returns_every_order_that_was_open(harness: FakeHarness) -> None:
    """cancel_all returns every order that was open at call time with its resulting state."""
    adapter, session, instrument = _ready(harness)
    await adapter.place_order(
        session,
        _intent(
            instrument,
            "a",
            order_type=OrderType.LIMIT,
            limit_price="90",
            time_in_force=TimeInForce.GTC,
        ),
    )
    await adapter.place_order(
        session,
        _intent(
            instrument,
            "b",
            order_type=OrderType.LIMIT,
            limit_price="80",
            time_in_force=TimeInForce.GTC,
        ),
    )
    closed = await adapter.cancel_all(session, instrument)
    assert {order.client_order_id: order.status for order in closed} == {
        "a": OrderStatus.CANCELLED,
        "b": OrderStatus.CANCELLED,
    }
    assert await adapter.get_open_orders(session) == []


async def test_close_position_closes_the_open_size_without_flipping(harness: FakeHarness) -> None:
    """close_position: reduces only; with quantity None closes the full
    position read at call time; never flips a position; in hedge mode
    requires position_side (use capabilities.position_modes to decide
    which applies).
    """
    adapter, session, instrument = _ready(harness)
    await adapter.place_order(session, _intent(instrument, "long"))
    if PositionMode.HEDGE in adapter.capabilities.position_modes:
        with pytest.raises(ValidationFailed):
            await adapter.close_position(session, instrument, None, "missing-side", None)
        assert (await adapter.get_positions(session))[0].size == Decimal("1")
    side = _close_side(adapter)
    closed = await adapter.close_position(session, instrument, None, "flat", side)
    assert closed.status is OrderStatus.FILLED
    assert await adapter.get_positions(session) == []
    await adapter.place_order(session, _intent(instrument, "long-again"))
    with pytest.raises(TradingError):
        await adapter.close_position(session, instrument, Decimal("2"), "too-big", side)
    left = await adapter.get_positions(session)
    assert len(left) == 1
    assert left[0].side is PositionSide.LONG
    assert left[0].size == Decimal("1")


async def test_reduce_only_that_does_not_reduce_is_rejected(harness: FakeHarness) -> None:
    """reduce-only: an order that would not reduce the position is rejected,
    never silently turned into an opening order.
    """
    adapter, session, instrument = _ready(harness)
    with pytest.raises(TradingError):
        await adapter.place_order(
            session,
            _intent(instrument, "naked", order_side=OrderSide.SELL, reduce_only=True),
        )
    assert await adapter.get_positions(session) == []
    assert await adapter.get_order_by_client_id(session, instrument, "naked") is None


@pytest.mark.needs_faults
async def test_open_orders_fills_and_positions_are_complete(harness: FakeHarness) -> None:
    """get_open_orders, get_fills and get_positions are complete after a mix
    of placed, partly filled, filled and cancelled orders.
    """
    adapter, session, instrument = _ready(harness)
    await adapter.place_order(session, _intent(instrument, "filled"))
    harness.fault_injector.arm_partial_fill("place_order", Decimal("0.5"))
    partial = await adapter.place_order(
        session,
        _intent(
            instrument,
            "partial",
            order_type=OrderType.LIMIT,
            limit_price="100",
            time_in_force=TimeInForce.GTC,
        ),
    )
    assert partial.status is OrderStatus.PARTIALLY_FILLED
    await adapter.place_order(
        session,
        _intent(
            instrument,
            "resting",
            order_type=OrderType.LIMIT,
            limit_price="90",
            time_in_force=TimeInForce.GTC,
        ),
    )
    await adapter.place_order(
        session,
        _intent(
            instrument,
            "dropped",
            order_type=OrderType.LIMIT,
            limit_price="80",
            time_in_force=TimeInForce.GTC,
        ),
    )
    await adapter.cancel_order(session, instrument, "dropped")
    open_ids = {order.client_order_id for order in await adapter.get_open_orders(session)}
    assert open_ids == {"partial", "resting"}
    quantities = {
        fill.client_order_id: fill.quantity for fill in await adapter.get_fills(session, SINCE)
    }
    assert quantities == {"filled": Decimal("1"), "partial": Decimal("0.5")}
    positions = await adapter.get_positions(session)
    assert len(positions) == 1
    assert positions[0].side is PositionSide.LONG
    assert positions[0].size == Decimal("1.5")


async def test_returned_numbers_are_decimals(harness: FakeHarness) -> None:
    """Money: every numeric field returned is Decimal (walk the returned
    models and assert no float anywhere).
    """
    adapter, session, instrument = _ready(harness)
    order = await adapter.place_order(session, _intent(instrument, "money"))
    _reject_floats(order, "order")
    _reject_floats(await adapter.get_balances(session), "balances")
    _reject_floats(await adapter.get_positions(session), "positions")
    _reject_floats(await adapter.get_open_orders(session), "open")
    _reject_floats(await adapter.get_fills(session, SINCE), "fills")
    _reject_floats(await adapter.list_instruments(session), "instruments")
    _reject_floats(await adapter.get_funding_payments(session, SINCE), "funding")
    _reject_floats(adapter.capabilities, "capabilities")


async def test_leverage_above_the_maximum_is_rejected(harness: FakeHarness) -> None:
    """set_leverage above the instrument maximum raises ValidationFailed."""
    adapter, session, instrument = _ready(harness)
    with pytest.raises(ValidationFailed):
        await adapter.set_leverage(
            session,
            instrument,
            instrument.max_leverage + 1,
            MarginMode.CROSS,
        )


@pytest.mark.needs_faults
async def test_leverage_and_tp_sl_do_not_succeed_when_unclear(harness: FakeHarness) -> None:
    """set_leverage and set_tp_sl never return success on an unclear result."""
    for method_name, operation, call in (
        (
            "arm_timeout_before_send",
            "set_leverage",
            lambda adapter, session, instrument: adapter.set_leverage(
                session, instrument, 2, MarginMode.CROSS
            ),
        ),
        (
            "arm_timeout_after_send",
            "set_leverage",
            lambda adapter, session, instrument: adapter.set_leverage(
                session, instrument, 2, MarginMode.CROSS
            ),
        ),
        (
            "arm_timeout_before_send",
            "set_tp_sl",
            lambda adapter, session, instrument: adapter.set_tp_sl(
                session, instrument, Decimal("120"), Decimal("80")
            ),
        ),
        (
            "arm_timeout_after_send",
            "set_tp_sl",
            lambda adapter, session, instrument: adapter.set_tp_sl(
                session, instrument, Decimal("120"), Decimal("80")
            ),
        ),
    ):
        adapter, session, instrument = _ready(harness)
        getattr(harness.fault_injector, method_name)(operation)
        with pytest.raises(UnknownOutcome):
            await call(adapter, session, instrument)


@pytest.mark.needs_faults
async def test_private_stream_reports_activity_and_a_gap(harness: FakeHarness) -> None:
    """subscribe_private yields only real events produced by activity, and a
    forced disconnect yields ConnectionEvent RECONNECTED_WITH_GAP; after the
    gap, get_open_orders and get_fills still show the truth.
    """
    adapter, session, instrument = _ready(harness)
    await adapter.place_order(
        session,
        _intent(
            instrument,
            "rest",
            order_type=OrderType.LIMIT,
            limit_price="90",
            time_in_force=TimeInForce.GTC,
        ),
    )
    harness.fault_injector.disconnect_with_gap()
    events = [event async for event in adapter.subscribe_private(session)]
    order_ids = [
        event.order.client_order_id for event in events if isinstance(event, OrderUpdate)
    ]
    assert order_ids == ["rest"]
    assert not any(isinstance(event, FillEvent) for event in events)
    gaps = [event for event in events if isinstance(event, ConnectionEvent)]
    assert len(gaps) == 1
    assert gaps[0].kind is ConnectionEventKind.RECONNECTED_WITH_GAP
    assert secret_text() not in gaps[0].message
    open_ids = {order.client_order_id for order in await adapter.get_open_orders(session)}
    assert open_ids == {"rest"}
    assert await adapter.get_fills(session, SINCE) == []


async def test_aclose_blocks_later_calls_and_can_be_repeated(harness: FakeHarness) -> None:
    """aclose: after aclose, further calls raise a TradingError and a second
    aclose does not raise.
    """
    adapter, session, _instrument_row = _ready(harness)
    await adapter.aclose()
    await adapter.aclose()
    with pytest.raises(TradingError):
        await adapter.ping(session)


async def test_accounts_stay_isolated_under_concurrent_orders(harness: FakeHarness) -> None:
    """Concurrency: place orders for two different accounts at the same time
    with asyncio.gather; each account sees only its own orders, fills and
    balances.
    """
    adapter, _session, instrument = _ready(harness)

    async def place(account: str, client: str) -> None:
        await adapter.place_order(harness.make_session(account), _intent(instrument, client))

    await asyncio.gather(place("A", "a-1"), place("B", "b-1"))
    session_a = harness.make_session("A")
    session_b = harness.make_session("B")
    assert await adapter.get_order_by_client_id(session_a, instrument, "a-1") is not None
    assert await adapter.get_order_by_client_id(session_a, instrument, "b-1") is None
    assert await adapter.get_order_by_client_id(session_b, instrument, "b-1") is not None
    assert await adapter.get_order_by_client_id(session_b, instrument, "a-1") is None
    fills_a = {fill.client_order_id for fill in await adapter.get_fills(session_a, SINCE)}
    fills_b = {fill.client_order_id for fill in await adapter.get_fills(session_b, SINCE)}
    assert fills_a == {"a-1"}
    assert fills_b == {"b-1"}
    balances_a = await adapter.get_balances(session_a)
    balances_b = await adapter.get_balances(session_b)
    assert {row.account_ref for row in balances_a} == {"A"}
    assert {row.account_ref for row in balances_b} == {"B"}


@pytest.mark.needs_faults
async def test_a_fault_for_one_account_does_not_affect_the_other(harness: FakeHarness) -> None:
    """Concurrency: a fault armed for one account does not affect the other."""
    adapter, _session, instrument = _ready(harness)
    harness.fault_injector.arm_reject("place_order", account_ref="B")

    async def place(account: str, client: str) -> object:
        try:
            return await adapter.place_order(
                harness.make_session(account),
                _intent(instrument, client),
            )
        except TradingError as exc:
            return exc

    first, second = await asyncio.gather(place("A", "a-ok"), place("B", "b-no"))
    assert getattr(first, "status", None) is OrderStatus.FILLED
    assert isinstance(second, ExchangeRejected)
    session_a = harness.make_session("A")
    session_b = harness.make_session("B")
    assert await adapter.get_order_by_client_id(session_b, instrument, "b-no") is None
    fills_a = {fill.client_order_id for fill in await adapter.get_fills(session_a, SINCE)}
    assert fills_a == {"a-ok"}
    assert await adapter.get_fills(session_b, SINCE) == []


def test_fake_harness_provides_a_fault_injector(harness: FakeHarness) -> None:
    """The fake harness provides a fault injector, so a skip cannot hide the fake's coverage."""
    assert harness.name.startswith("fake")
    assert harness.fault_injector is not None
    assert harness.fault_injector.supported_kinds()
