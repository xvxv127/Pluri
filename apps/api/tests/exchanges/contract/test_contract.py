"""Adapter contract suite. Parametrized by harness so another venue can reuse it."""

import asyncio
import inspect
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from decimal import ROUND_UP, Decimal

import pytest
from pydantic import TypeAdapter, ValidationError
from tests.exchanges.contract.fake_harness import FakeHarness
from tests.exchanges.contract.harness import ContractHarness, FaultInjector
from tests.exchanges.contract.harness_list import HARNESSES

from pluri_api.domain.enums import (
    CancelOutcome,
    ConnectionEventKind,
    CredentialStyle,
    ExchangeEnvironment,
    MarginMode,
    MarketOrderStyle,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionMode,
    PositionSide,
    TimeInForce,
    TpSlStyle,
)
from pluri_api.domain.errors import (
    AuthFailed,
    ExchangeDown,
    ExchangeRejected,
    InsufficientMargin,
    NotSupported,
    RateLimited,
    TradingError,
    UnknownOutcome,
    ValidationFailed,
)
from pluri_api.domain.models import (
    Balance,
    CancelAllResult,
    ExchangeOrder,
    Fill,
    FundingPayment,
    Instrument,
    OrderIntent,
    Position,
    ShortId,
)
from pluri_api.domain.money import round_price_to_tick
from pluri_api.exchanges.base import CredentialCheck, ExchangeAdapter
from pluri_api.exchanges.capabilities import ExchangeCapabilities
from pluri_api.exchanges.events import AccountEvent, ConnectionEvent, FillEvent, OrderUpdate
from pluri_api.exchanges.rate_limits import RateLimitConfig
from pluri_api.exchanges.session import AdapterSession

MID = Decimal("100")
SPREAD = Decimal("0")
_SINCE_YEAR = 2020

OPERATIONS = [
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
    "place_order",
    "cancel_order",
    "cancel_all",
    "close_position",
    "set_leverage",
    "set_tp_sl",
]

ERROR_KINDS = [
    ("REJECT", ExchangeRejected),
    ("RATE_LIMITED", RateLimited),
    ("TIMEOUT_BEFORE_SEND", UnknownOutcome),
    ("TIMEOUT_AFTER_SEND", UnknownOutcome),
    ("AUTH_FAILED", AuthFailed),
    ("EXCHANGE_DOWN", ExchangeDown),
]

# Tests whose body places, cancels, or closes. Skipped per required capability.
_TRADING_TESTS = frozenset(
    {
        "test_cancelled_place_order_is_not_swallowed",
        "test_place_order_keeps_a_single_order_for_one_client_id",
        "test_simultaneous_same_client_order_id_creates_one_order",
        "test_rejected_order_leaves_nothing",
        "test_unknown_outcomes_are_not_retried",
        "test_timeout_after_send_on_a_resting_limit",
        "test_timeout_after_send_on_close_position",
        "test_missing_order_lookup_returns_none",
        "test_stale_lookup_none_must_be_rechecked",
        "test_order_lookup_by_venue_id_finds_the_placed_order",
        "test_cancel_of_a_terminal_order_returns_its_final_state",
        "test_cancel_all_returns_every_order_that_was_open",
        "test_cancel_all_with_nothing_open_returns_empty_items",
        "test_cancel_all_instrument_filter_only_touches_that_instrument",
        "test_cancel_all_marks_every_item_cancelled",
        "test_cancel_all_never_marks_a_still_open_order_cancelled",
        "test_close_position_closes_the_open_size_without_flipping",
        "test_close_position_can_be_partial_and_hedge_sides_stay_separate",
        "test_close_position_without_a_slippage_cap_follows_the_venue_style",
        "test_reduce_only_that_does_not_reduce_is_rejected",
        "test_open_orders_fills_and_positions_are_complete",
        "test_returned_numbers_are_decimals",
        "test_private_stream_reports_activity_and_a_gap",
        "test_dropped_events_stream_still_shows_the_fill",
        "test_aclose_blocks_later_calls_and_can_be_repeated",
        "test_accounts_stay_isolated_under_concurrent_orders",
        "test_one_account_trades_while_the_other_is_delayed",
        "test_a_fault_for_one_account_does_not_affect_the_other",
        "test_insufficient_margin_creates_nothing",
        "test_take_profit_on_the_intent_follows_the_venue_style",
        "test_post_only_cross_is_rejected",
        "test_orders_and_fills_carry_instrument_and_side",
        "test_leverage_above_the_maximum_is_rejected",
        "test_leverage_and_tp_sl_do_not_succeed_when_unclear",
        "test_get_leverage_returns_a_leverage_setting",
        "test_get_leverage_matches_set_leverage",
        "test_get_leverage_rejects_a_foreign_instrument",
    }
)

# "trading" means the adapter is not read-only: it can place and cancel.
_TEST_CAPABILITIES: dict[str, frozenset[str]] = {
    "test_cancelled_place_order_is_not_swallowed": frozenset({"trading"}),
    "test_place_order_keeps_a_single_order_for_one_client_id": frozenset(
        {"trading", "supports_order_lookup_by_client_id"}
    ),
    "test_simultaneous_same_client_order_id_creates_one_order": frozenset(
        {"trading", "supports_order_lookup_by_client_id"}
    ),
    "test_rejected_order_leaves_nothing": frozenset(
        {"trading", "supports_order_lookup_by_client_id"}
    ),
    "test_unknown_outcomes_are_not_retried": frozenset(
        {"trading", "supports_order_lookup_by_client_id"}
    ),
    "test_timeout_after_send_on_a_resting_limit": frozenset(
        {"trading", "supports_order_lookup_by_client_id"}
    ),
    "test_timeout_after_send_on_close_position": frozenset(
        {"trading", "can_close_positions", "supports_order_lookup_by_client_id"}
    ),
    "test_missing_order_lookup_returns_none": frozenset(
        {"trading", "supports_order_lookup_by_client_id"}
    ),
    "test_stale_lookup_none_must_be_rechecked": frozenset(
        {"trading", "supports_order_lookup_by_client_id"}
    ),
    "test_order_lookup_by_venue_id_finds_the_placed_order": frozenset({"trading"}),
    "test_cancel_of_a_terminal_order_returns_its_final_state": frozenset({"trading"}),
    "test_cancel_all_returns_every_order_that_was_open": frozenset(
        {"trading", "supports_cancel_all"}
    ),
    "test_cancel_all_with_nothing_open_returns_empty_items": frozenset(
        {"trading", "supports_cancel_all"}
    ),
    "test_cancel_all_instrument_filter_only_touches_that_instrument": frozenset(
        {"trading", "supports_cancel_all"}
    ),
    "test_cancel_all_marks_every_item_cancelled": frozenset(
        {"trading", "supports_cancel_all"}
    ),
    "test_cancel_all_never_marks_a_still_open_order_cancelled": frozenset(
        {"trading", "supports_cancel_all"}
    ),
    "test_close_position_closes_the_open_size_without_flipping": frozenset(
        {"trading", "can_close_positions"}
    ),
    "test_close_position_can_be_partial_and_hedge_sides_stay_separate": frozenset(
        {"trading", "can_close_positions"}
    ),
    "test_close_position_without_a_slippage_cap_follows_the_venue_style": frozenset(
        {"trading", "can_close_positions", "supports_order_lookup_by_client_id"}
    ),
    "test_reduce_only_that_does_not_reduce_is_rejected": frozenset(
        {"trading", "supports_reduce_only", "supports_order_lookup_by_client_id"}
    ),
    "test_open_orders_fills_and_positions_are_complete": frozenset({"trading"}),
    "test_returned_numbers_are_decimals": frozenset({"trading"}),
    "test_private_stream_reports_activity_and_a_gap": frozenset(
        {"trading", "supports_private_stream"}
    ),
    "test_dropped_events_stream_still_shows_the_fill": frozenset(
        {"trading", "supports_private_stream"}
    ),
    "test_aclose_blocks_later_calls_and_can_be_repeated": frozenset({"trading"}),
    "test_accounts_stay_isolated_under_concurrent_orders": frozenset(
        {"trading", "supports_order_lookup_by_client_id"}
    ),
    "test_one_account_trades_while_the_other_is_delayed": frozenset({"trading"}),
    "test_a_fault_for_one_account_does_not_affect_the_other": frozenset(
        {"trading", "supports_order_lookup_by_client_id"}
    ),
    "test_insufficient_margin_creates_nothing": frozenset(
        {"trading", "supports_order_lookup_by_client_id"}
    ),
    "test_take_profit_on_the_intent_follows_the_venue_style": frozenset(
        {"trading", "supports_order_lookup_by_client_id"}
    ),
    "test_post_only_cross_is_rejected": frozenset(
        {"trading", "supports_order_lookup_by_client_id"}
    ),
    "test_orders_and_fills_carry_instrument_and_side": frozenset(
        {"trading", "supports_order_lookup_by_client_id"}
    ),
    "test_leverage_above_the_maximum_is_rejected": frozenset(
        {"trading", "supports_set_leverage"}
    ),
    "test_leverage_and_tp_sl_do_not_succeed_when_unclear": frozenset(
        {"trading", "supports_set_leverage", "supports_tp_sl"}
    ),
    "test_get_leverage_returns_a_leverage_setting": frozenset(
        {"trading", "supports_set_leverage"}
    ),
    "test_get_leverage_matches_set_leverage": frozenset({"trading", "supports_set_leverage"}),
    "test_get_leverage_rejects_a_foreign_instrument": frozenset(
        {"trading", "supports_set_leverage"}
    ),
}

_OPERATION_CAPABILITIES: dict[str, frozenset[str]] = {
    "place_order": frozenset({"trading"}),
    "cancel_order": frozenset({"trading"}),
    "cancel_all": frozenset({"trading", "supports_cancel_all"}),
    "close_position": frozenset({"trading", "can_close_positions"}),
    "set_leverage": frozenset({"trading", "supports_set_leverage"}),
    "get_leverage": frozenset({"trading", "supports_set_leverage"}),
    "set_tp_sl": frozenset({"trading", "supports_tp_sl"}),
}

_TRADING_SOURCE_MARKERS = (
    ".place_order(",
    ".cancel_order(",
    ".cancel_all(",
    ".close_position(",
    ".set_leverage(",
    ".set_tp_sl(",
)

_SOURCE_SCAN_ALLOWLIST = frozenset(
    {
        "test_public_methods_raise_only_trading_errors",
        "test_read_only_stub_writes_raise_not_supported",
        "test_every_trading_test_has_a_capability_mapping",
        "test_trading_harness_is_not_skipped_for_supported_operations",
    }
)


def _capability_holds(caps: ExchangeCapabilities, name: str) -> bool:
    if name == "trading":
        return caps.read_only is False
    value = getattr(caps, name)
    if not isinstance(value, bool):
        raise AssertionError(f"{name} is not a boolean capability")
    return value


def skips_because_unsupported(
    caps: ExchangeCapabilities,
    required: frozenset[str],
) -> bool:
    """Skip a trading test when the adapter is read-only or lacks a required capability."""
    if not required:
        return False
    if caps.read_only:
        return True
    return any(not _capability_holds(caps, name) for name in required)


def skips_because_read_only(read_only: bool, places_or_cancels: bool) -> bool:
    """Kept for the read-only meaning: no trading at all when read_only is true."""
    return places_or_cancels and read_only is True


@pytest.fixture(params=HARNESSES, ids=[name for name, _build in HARNESSES])
def harness(request: pytest.FixtureRequest) -> ContractHarness:
    _name, build = request.param
    return build()


@pytest.fixture(autouse=True)
def _skip_trading_when_unsupported(
    request: pytest.FixtureRequest,
    harness: ContractHarness,
) -> None:
    name = request.node.originalname or request.node.name
    required = _TEST_CAPABILITIES.get(name)
    if required is None:
        return
    caps = harness.make_adapter().capabilities
    if skips_because_unsupported(caps, required):
        pytest.skip("adapter does not support every operation this test needs")


@pytest.fixture(autouse=True)
def _skip_when_faults_are_unavailable(
    request: pytest.FixtureRequest,
    harness: ContractHarness,
) -> None:
    marked = request.node.get_closest_marker("needs_faults") is not None
    if marked and harness.fault_injector is None:
        pytest.skip("this adapter cannot simulate faults")


def _since() -> datetime:
    return datetime(_SINCE_YEAR, 1, 1, tzinfo=UTC)


def _instrument(harness: ContractHarness) -> Instrument:
    tradable = [item for item in harness.instruments() if item.api_tradable]
    assert tradable, "the harness must offer a tradable instrument"
    return tradable[0]


def _leverage(instrument: Instrument) -> int:
    return instrument.max_leverage


def _opening_quantity(instrument: Instrument, price: Decimal) -> Decimal:
    unit = price * instrument.contract_multiplier
    steps = (instrument.min_notional / unit / instrument.lot_size).to_integral_value(ROUND_UP)
    if steps < 2:
        steps = Decimal(2)
    if steps % 2 != 0:
        steps += 1
    return steps * instrument.lot_size


def _not_a_lot(instrument: Instrument) -> Decimal:
    return instrument.lot_size * Decimal("3") / Decimal("2")


def _on_tick(instrument: Instrument, price: Decimal) -> Decimal:
    return round_price_to_tick(price, instrument.tick_size, "down")


def _resting_buy_prices(instrument: Instrument, mid: Decimal) -> tuple[Decimal, Decimal]:
    tick = instrument.tick_size
    return _on_tick(instrument, mid - tick), _on_tick(instrument, mid - (tick * 2))


def _ready(
    harness: ContractHarness,
    account: str = "acct-1",
) -> tuple[ExchangeAdapter, AdapterSession, Instrument]:
    adapter = harness.make_adapter()
    instrument = _instrument(harness)
    harness.set_market(instrument.canonical_symbol, MID, SPREAD)
    return adapter, harness.make_session(account), instrument


def _faults(harness: ContractHarness) -> FaultInjector:
    injector = harness.fault_injector
    assert injector is not None
    return injector


def _fill_matches_order(
    fill: Fill,
    client_order_id: str,
    exchange_order_id: str | None,
) -> bool:
    if fill.client_order_id == client_order_id:
        return True
    return (
        fill.client_order_id is None
        and exchange_order_id is not None
        and fill.exchange_order_id == exchange_order_id
    )


async def _retry_same_client_id(
    harness: ContractHarness,
    retry: Callable[[], Awaitable[ExchangeOrder]],
) -> ExchangeOrder:
    try:
        return await retry()
    except UnknownOutcome as error:
        assert error.conclusive_after_ms is not None
        harness.advance_past_conclusive(error)
        return await retry()


def _hedge(harness: ContractHarness, account_ref: str) -> bool:
    return harness.account_position_mode(account_ref) is PositionMode.HEDGE


def _close_side(harness: ContractHarness, account_ref: str) -> PositionSide | None:
    if _hedge(harness, account_ref):
        return PositionSide.LONG
    return None


def _trade_quantity(instrument: Instrument) -> Decimal:
    _near, farther = _resting_buy_prices(instrument, MID)
    return _opening_quantity(instrument, farther)


def _intent(
    harness: ContractHarness,
    instrument: Instrument,
    label: str,
    **overrides: object,
) -> OrderIntent:
    payload: dict[str, object] = {
        "client_order_id": harness.client_id(label),
        "instrument": instrument,
        "order_side": OrderSide.BUY,
        "order_type": OrderType.MARKET,
        "quantity": _trade_quantity(instrument),
        "limit_price": None,
        "time_in_force": TimeInForce.IOC,
        "reduce_only": False,
        "leverage": _leverage(instrument),
        "max_slippage_bps": 100,
    }
    payload.update(overrides)
    return OrderIntent.model_validate(payload)


def _limit(
    harness: ContractHarness,
    instrument: Instrument,
    label: str,
    price: Decimal,
    **overrides: object,
) -> OrderIntent:
    time_in_force = overrides.pop("time_in_force", TimeInForce.GTC)
    return _intent(
        harness,
        instrument,
        label,
        order_type=OrderType.LIMIT,
        limit_price=price,
        time_in_force=time_in_force,
        max_slippage_bps=None,
        **overrides,
    )


def _hidden(harness: ContractHarness, text: str) -> None:
    for secret in harness.secret_values():
        assert secret not in text


def _position_key(positions: list[Position]) -> tuple[tuple[PositionSide, Decimal], ...]:
    return tuple(sorted((item.side, item.size) for item in positions))


async def _read_stream(
    adapter: ExchangeAdapter,
    session: AdapterSession,
    limit: int = 20,
) -> list[AccountEvent]:
    events: list[AccountEvent] = []
    async with asyncio.timeout(5):
        async for event in adapter.subscribe_private(session):
            events.append(event)
            if len(events) >= limit:
                break
    return events


async def _call(
    harness: ContractHarness,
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
    elif operation == "get_leverage":
        await adapter.get_leverage(session, instrument)
    elif operation == "get_order_by_client_id":
        await adapter.get_order_by_client_id(session, instrument, harness.client_id("missing"))
    elif operation == "get_order_by_venue_id":
        await adapter.get_order_by_venue_id(session, instrument, "9000000000001")
    elif operation == "get_fills":
        await adapter.get_fills(session, _since())
    elif operation == "get_funding_payments":
        await adapter.get_funding_payments(session, _since())
    elif operation == "place_order":
        await adapter.place_order(session, _intent(harness, instrument, "faulted"))
    elif operation == "cancel_order":
        near, _farther = _resting_buy_prices(instrument, MID)
        await adapter.place_order(session, _limit(harness, instrument, "to-cancel", near))
        await adapter.cancel_order(session, instrument, harness.client_id("to-cancel"))
    elif operation == "cancel_all":
        await adapter.cancel_all(session, instrument)
    elif operation == "close_position":
        await adapter.place_order(session, _intent(harness, instrument, "open-for-close"))
        await adapter.close_position(
            session,
            instrument,
            None,
            harness.client_id("close-fault"),
            _close_side(harness, session.account_ref),
            max_slippage_bps=100,
        )
    elif operation == "set_leverage":
        await adapter.set_leverage(session, instrument, _leverage(instrument), MarginMode.CROSS)
    elif operation == "set_tp_sl":
        await adapter.set_tp_sl(
            session,
            instrument,
            MID + instrument.tick_size,
            MID - instrument.tick_size,
        )
    else:
        raise AssertionError(operation)


def _arm(injector: FaultInjector, operation: str, kind: str) -> None:
    if kind == "REJECT":
        injector.arm_reject(operation)
    elif kind == "RATE_LIMITED":
        injector.arm_rate_limit(operation)
    elif kind == "TIMEOUT_BEFORE_SEND":
        injector.arm_timeout_before_send(operation)
    elif kind == "TIMEOUT_AFTER_SEND":
        injector.arm_timeout_after_send(operation)
    elif kind == "AUTH_FAILED":
        injector.arm_auth_failure(operation)
    elif kind == "EXCHANGE_DOWN":
        injector.arm_exchange_down(operation)
    else:
        raise AssertionError(kind)


async def test_exchange_code_and_capabilities_are_consistent(harness: ContractHarness) -> None:
    """exchange_code is lowercase and matches capabilities.exchange_code;
    capabilities are internally consistent; can_close_positions implies
    reduce-only support and a writable adapter.
    """
    adapter = harness.make_adapter()
    caps = adapter.capabilities
    assert adapter.exchange_code == adapter.exchange_code.lower()
    assert adapter.exchange_code == caps.exchange_code
    if caps.can_close_positions:
        assert caps.supports_close_position is True
        assert caps.supports_reduce_only is True
        assert caps.read_only is False
    has_alo = TimeInForce.ALO in caps.supported_time_in_force
    assert caps.supports_post_only is has_alo
    if caps.supports_order_lookup_by_client_id:
        assert caps.supports_client_order_id is True
    if caps.market_order_style is MarketOrderStyle.IOC_LIMIT_WITH_SLIPPAGE:
        assert OrderType.LIMIT in caps.supported_order_types
    if caps.supports_leverage_per_side:
        assert PositionMode.HEDGE in caps.position_modes
    if caps.read_only:
        assert caps.supports_cancel_all is False
        assert caps.supports_set_leverage is False
        assert caps.supports_tp_sl is False
        assert caps.supports_private_stream is False
        assert caps.supports_close_position is False


async def test_secrets_never_appear_in_session_or_credential_results(
    harness: ContractHarness,
) -> None:
    """validate_credentials returns external_account_ref and never includes
    secrets in any field; AdapterSession repr, str, model_dump and JSON
    never reveal secrets; error messages from failed calls never contain
    the session secrets.
    """
    if harness.make_adapter().capabilities.read_only:
        pytest.skip("read-only adapter has no key, so credential checks are NotSupported")
    adapter, session, _instrument_row = _ready(harness)
    visible = " ".join(
        [repr(session), str(session), str(session.model_dump()), session.model_dump_json()]
    )
    _hidden(harness, visible)
    check = await adapter.validate_credentials(session)
    assert check.external_account_ref
    reported = " ".join(
        [repr(check), str(check), check.model_dump_json(), str(check.model_dump())]
    )
    _hidden(harness, reported)


@pytest.mark.needs_faults
async def test_auth_failure_does_not_reveal_secrets(harness: ContractHarness) -> None:
    """error messages from failed calls never contain the session secrets
    (arm an auth failure and check the message and repr).
    """
    adapter, session, _instrument_row = _ready(harness)
    _faults(harness).arm_auth_failure("ping")
    with pytest.raises(AuthFailed) as caught:
        await adapter.ping(session)
    _hidden(harness, str(caught.value))
    _hidden(harness, repr(caught.value))


@pytest.mark.needs_faults
@pytest.mark.parametrize("kind,expected", ERROR_KINDS)
@pytest.mark.parametrize("operation", OPERATIONS)
async def test_public_methods_raise_only_trading_errors(
    harness: ContractHarness,
    operation: str,
    kind: str,
    expected: type[TradingError],
) -> None:
    """Every public method raises only TradingError subclasses (arm each fault
    kind that the harness supports and check the exception type).
    """
    injector = _faults(harness)
    required = _OPERATION_CAPABILITIES.get(operation, frozenset())
    if skips_because_unsupported(harness.make_adapter().capabilities, required):
        pytest.skip("adapter does not support this trading operation")
    if kind not in injector.supported_kinds(operation):
        pytest.skip(f"{operation} does not support fault kind {kind}")
    adapter, session, instrument = _ready(harness)
    if operation == "cancel_all":
        near, _farther = _resting_buy_prices(instrument, MID)
        await adapter.place_order(session, _limit(harness, instrument, "fault-all", near))
    _arm(injector, operation, kind)
    if kind == "TIMEOUT_BEFORE_SEND":
        with pytest.raises((UnknownOutcome, ExchangeDown)):
            await _call(harness, adapter, session, instrument, operation)
        return
    if operation == "cancel_all" and kind == "REJECT":
        try:
            result = await adapter.cancel_all(session, instrument)
        except ExchangeRejected:
            return
        assert isinstance(result, CancelAllResult)
        assert result.items
        assert all(item.outcome is CancelOutcome.REJECTED for item in result.items)
        return
    if operation == "cancel_all" and kind == "TIMEOUT_AFTER_SEND":
        result = await adapter.cancel_all(session, instrument)
        assert isinstance(result, CancelAllResult)
        assert result.items
        assert all(item.outcome is CancelOutcome.UNKNOWN for item in result.items)
        assert all(item.conclusive_after_ms is not None for item in result.items)
        return
    with pytest.raises(expected):
        await _call(harness, adapter, session, instrument, operation)


@pytest.mark.needs_faults
async def test_cancelled_place_order_is_not_swallowed(harness: ContractHarness) -> None:
    """asyncio.CancelledError must propagate unchanged: cancel a task that is
    awaiting a delayed place_order and assert the cancellation is not
    swallowed or converted.
    """
    adapter, session, instrument = _ready(harness)
    injector = _faults(harness)
    injector.arm_delay("place_order", Decimal("30"))
    task = asyncio.create_task(adapter.place_order(session, _intent(harness, instrument, "slow")))
    await injector.wait_until_delay_started("place_order")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_place_order_keeps_a_single_order_for_one_client_id(
    harness: ContractHarness,
) -> None:
    """place_order: a valid order returns an ExchangeOrder with the same
    client_order_id; the same client_order_id with the same parameters
    returns the same order and creates exactly one order and one set of
    fills; the same client_order_id with different parameters is rejected;
    a rejected or invalid order leaves no order behind.
    """
    adapter, session, instrument = _ready(harness)
    same = harness.client_id("same")
    intent = _intent(harness, instrument, "same")
    first = await adapter.place_order(session, intent)
    assert first.client_order_id == same
    second = await adapter.place_order(session, intent)
    assert second.exchange_order_id == first.exchange_order_id
    fills = [
        fill
        for fill in await adapter.get_fills(session, _since())
        if _fill_matches_order(fill, same, first.exchange_order_id)
    ]
    assert len(fills) == 1
    positions = _position_key(await adapter.get_positions(session))
    stored = await adapter.get_order_by_client_id(session, instrument, same)
    assert stored is not None
    with pytest.raises((ExchangeRejected, ValidationFailed)):
        await adapter.place_order(
            session,
            _intent(harness, instrument, "same", order_side=OrderSide.SELL),
        )
    again = await adapter.get_order_by_client_id(session, instrument, same)
    assert again is not None
    assert again.exchange_order_id == stored.exchange_order_id
    assert again.status is stored.status
    assert again.filled_quantity == stored.filled_quantity
    fills_after = [
        fill
        for fill in await adapter.get_fills(session, _since())
        if _fill_matches_order(fill, same, first.exchange_order_id)
    ]
    assert [(fill.quantity, fill.price) for fill in fills_after] == [
        (fill.quantity, fill.price) for fill in fills
    ]
    assert _position_key(await adapter.get_positions(session)) == positions
    with pytest.raises(TradingError):
        await adapter.place_order(
            session,
            _intent(harness, instrument, "bad-lot", quantity=_not_a_lot(instrument)),
        )
    assert (
        await adapter.get_order_by_client_id(
            session, instrument, harness.client_id("bad-lot")
        )
        is None
    )


@pytest.mark.needs_faults
async def test_simultaneous_same_client_order_id_creates_one_order(
    harness: ContractHarness,
) -> None:
    """Two simultaneous place_order calls with the same client_order_id leave
    exactly one order and one set of fills.
    """
    adapter, session, instrument = _ready(harness)
    injector = _faults(harness)
    intent = _intent(harness, instrument, "race")
    injector.arm_delay("place_order", Decimal("1"))

    async def send() -> object:
        return await adapter.place_order(session, intent)

    async def release_after_start() -> None:
        await injector.wait_until_delay_started("place_order")
        injector.release_delays()

    first, second, _released = await asyncio.gather(send(), send(), release_after_start())
    assert getattr(first, "exchange_order_id", None) == getattr(second, "exchange_order_id", None)
    fills = [
        fill
        for fill in await adapter.get_fills(session, _since())
        if _fill_matches_order(
            fill,
            harness.client_id("race"),
            getattr(first, "exchange_order_id", None),
        )
    ]
    assert len(fills) == 1
    assert (
        await adapter.get_order_by_client_id(session, instrument, harness.client_id("race"))
        is not None
    )


@pytest.mark.needs_faults
async def test_rejected_order_leaves_nothing(harness: ContractHarness) -> None:
    """place_order: a rejected or invalid order leaves no order behind."""
    adapter, session, instrument = _ready(harness)
    _faults(harness).arm_reject("place_order")
    with pytest.raises(TradingError):
        await adapter.place_order(session, _intent(harness, instrument, "nope"))
    assert (
        await adapter.get_order_by_client_id(session, instrument, harness.client_id("nope"))
        is None
    )


@pytest.mark.needs_faults
async def test_unknown_outcomes_are_not_retried(harness: ContractHarness) -> None:
    """Unknown outcomes: a timeout after send raises UnknownOutcome, then
    get_order_by_client_id finds the order and retrying with the same id
    creates no duplicate; a timeout before send raises UnknownOutcome and
    the lookup returns None (confirmed absent); never retry internally:
    the injected call counter shows exactly one attempt per call.
    """
    adapter, session, instrument = _ready(harness)
    injector = _faults(harness)
    intent = _intent(harness, instrument, "after")
    injector.arm_timeout_after_send("place_order")
    with pytest.raises(UnknownOutcome):
        await adapter.place_order(session, intent)
    assert injector.call_count("place_order") == 1
    found = await adapter.get_order_by_client_id(session, instrument, harness.client_id("after"))
    assert found is not None
    again = await _retry_same_client_id(
        harness, lambda: adapter.place_order(session, intent)
    )
    assert again.exchange_order_id == found.exchange_order_id
    after_fills = await adapter.get_fills(session, _since())
    after_positions = await adapter.get_positions(session)
    assert after_fills
    after_id = harness.client_id("after")
    assert all(
        _fill_matches_order(fill, after_id, found.exchange_order_id) for fill in after_fills
    )
    order_sign = Decimal("1") if found.order_side is OrderSide.BUY else Decimal("-1")
    fill_quantity = sum((order_sign * fill.quantity for fill in after_fills), Decimal("0"))
    net_position = sum(
        (
            position.size if position.side is PositionSide.LONG else -position.size
            for position in after_positions
        ),
        Decimal("0"),
    )
    assert net_position == fill_quantity
    assert sum((fill.quantity for fill in after_fills), Decimal("0")) == found.quantity

    quiet, quiet_session, quiet_instrument = _ready(harness)
    injector = _faults(harness)
    before_count = injector.call_count("place_order")
    injector.arm_timeout_before_send("place_order")
    with pytest.raises((UnknownOutcome, ExchangeDown)):
        await quiet.place_order(quiet_session, _intent(harness, quiet_instrument, "before"))
    assert injector.call_count("place_order") == before_count + 1
    assert (
        await quiet.get_order_by_client_id(
            quiet_session, quiet_instrument, harness.client_id("before")
        )
        is None
    )


@pytest.mark.needs_faults
async def test_timeout_after_send_on_a_resting_limit(harness: ContractHarness) -> None:
    """A timeout after send of a resting limit raises UnknownOutcome, the
    lookup finds that order, and a retry returns it without a second order.
    """
    adapter, session, instrument = _ready(harness)
    injector = _faults(harness)
    near, _farther = _resting_buy_prices(instrument, MID)
    intent = _limit(harness, instrument, "rest-once", near)
    injector.arm_timeout_after_send("place_order")
    with pytest.raises(UnknownOutcome):
        await adapter.place_order(session, intent)
    assert injector.call_count("place_order") == 1
    rest_once = harness.client_id("rest-once")
    found = await adapter.get_order_by_client_id(session, instrument, rest_once)
    assert found is not None
    assert found.status is OrderStatus.OPEN
    again = await _retry_same_client_id(
        harness, lambda: adapter.place_order(session, intent)
    )
    assert again.exchange_order_id == found.exchange_order_id
    assert [
        fill
        for fill in await adapter.get_fills(session, _since())
        if _fill_matches_order(fill, rest_once, found.exchange_order_id)
    ] == []
    assert [order.client_order_id for order in await adapter.get_open_orders(session)] == [
        rest_once
    ]


@pytest.mark.needs_faults
async def test_timeout_after_send_on_close_position(harness: ContractHarness) -> None:
    """A full close that times out after send leaves one filled close; a retry
    returns it, the position is flat, and exactly one closing fill exists.
    """
    adapter, session, instrument = _ready(harness)
    injector = _faults(harness)
    await adapter.place_order(session, _intent(harness, instrument, "open"))
    injector.arm_timeout_after_send("close_position")
    side = _close_side(harness, session.account_ref)
    with pytest.raises(UnknownOutcome):
        await adapter.close_position(
            session,
            instrument,
            None,
            harness.client_id("close-once"),
            side,
            max_slippage_bps=100,
        )
    assert injector.call_count("close_position") == 1
    found = await adapter.get_order_by_client_id(
        session, instrument, harness.client_id("close-once")
    )
    assert found is not None
    assert found.status is OrderStatus.FILLED
    again = await _retry_same_client_id(
        harness,
        lambda: adapter.close_position(
            session,
            instrument,
            None,
            harness.client_id("close-once"),
            side,
            max_slippage_bps=100,
        ),
    )
    assert again.exchange_order_id == found.exchange_order_id
    assert await adapter.get_positions(session) == []
    closing = [
        fill
        for fill in await adapter.get_fills(session, _since())
        if _fill_matches_order(
            fill, harness.client_id("close-once"), found.exchange_order_id
        )
    ]
    assert len(closing) == 1


async def test_missing_order_lookup_returns_none(harness: ContractHarness) -> None:
    """get_order_by_client_id returns None only for an order that never existed."""
    adapter, session, instrument = _ready(harness)
    await adapter.place_order(session, _intent(harness, instrument, "live"))
    assert (
        await adapter.get_order_by_client_id(session, instrument, harness.client_id("live"))
        is not None
    )
    assert (
        await adapter.get_order_by_client_id(session, instrument, harness.client_id("never"))
        is None
    )


@pytest.mark.needs_faults
async def test_stale_lookup_none_must_be_rechecked(harness: ContractHarness) -> None:
    """get_order_by_client_id returns None only for an order that never
    existed; with a stale lookup armed the engine-facing contract still
    allows None, so callers must re-check before concluding an order is absent.
    """
    adapter, session, instrument = _ready(harness)
    hidden = harness.client_id("hidden")
    await adapter.place_order(session, _intent(harness, instrument, "hidden"))
    _faults(harness).arm_stale_lookup(2)
    assert await adapter.get_order_by_client_id(session, instrument, hidden) is None
    assert await adapter.get_order_by_client_id(session, instrument, hidden) is None
    found = await adapter.get_order_by_client_id(session, instrument, hidden)
    assert found is not None
    assert found.client_order_id == hidden


async def test_cancel_of_a_terminal_order_returns_its_final_state(
    harness: ContractHarness,
) -> None:
    """cancel_order on an already terminal order returns its final state without raising."""
    adapter, session, instrument = _ready(harness)
    done = harness.client_id("done")
    filled = await adapter.place_order(session, _intent(harness, instrument, "done"))
    assert filled.status is OrderStatus.FILLED
    cancelled = await adapter.cancel_order(session, instrument, done)
    assert cancelled.status is OrderStatus.FILLED
    assert cancelled.client_order_id == done


async def test_cancel_all_returns_every_order_that_was_open(harness: ContractHarness) -> None:
    """cancel_all returns every order that was open at call time with its resulting state."""
    adapter, session, instrument = _ready(harness)
    near, farther = _resting_buy_prices(instrument, MID)
    await adapter.place_order(session, _limit(harness, instrument, "a", near))
    await adapter.place_order(session, _limit(harness, instrument, "b", farther))
    closed = await adapter.cancel_all(session, instrument)
    assert {item.client_order_id: item.outcome for item in closed.items} == {
        harness.client_id("a"): CancelOutcome.CANCELLED,
        harness.client_id("b"): CancelOutcome.CANCELLED,
    }
    assert await adapter.get_open_orders(session) == []


async def test_cancel_all_with_nothing_open_returns_empty_items(
    harness: ContractHarness,
) -> None:
    """A venue with nothing open returns an empty items list."""
    adapter, session, instrument = _ready(harness)
    result = await adapter.cancel_all(session, instrument)
    assert result.items == []
    assert await adapter.get_open_orders(session) == []


async def test_cancel_all_instrument_filter_only_touches_that_instrument(
    harness: ContractHarness,
) -> None:
    """cancel_all with an instrument cancels only that instrument's open orders."""
    tradable = [item for item in harness.instruments() if item.api_tradable]
    if len(tradable) < 2:
        pytest.skip("this harness offers only one tradable instrument")
    adapter, session, first = _ready(harness)
    second = tradable[1]
    harness.set_market(second.canonical_symbol, MID, SPREAD)
    near_first, _farther = _resting_buy_prices(first, MID)
    near_second, _farther_second = _resting_buy_prices(second, MID)
    await adapter.place_order(session, _limit(harness, first, "keep-filter-a", near_first))
    kept = await adapter.place_order(
        session, _limit(harness, second, "keep-filter-b", near_second)
    )
    result = await adapter.cancel_all(session, first)
    assert {item.client_order_id for item in result.items} == {
        harness.client_id("keep-filter-a")
    }
    assert all(item.outcome is CancelOutcome.CANCELLED for item in result.items)
    leftover = await adapter.get_open_orders(session)
    assert [order.client_order_id for order in leftover] == [kept.client_order_id]


async def test_cancel_all_marks_every_item_cancelled(harness: ContractHarness) -> None:
    """After a plain cancel_all, every returned item is CANCELLED."""
    adapter, session, instrument = _ready(harness)
    near, farther = _resting_buy_prices(instrument, MID)
    await adapter.place_order(session, _limit(harness, instrument, "plain-a", near))
    await adapter.place_order(session, _limit(harness, instrument, "plain-b", farther))
    result = await adapter.cancel_all(session, None)
    assert result.items
    assert all(item.outcome is CancelOutcome.CANCELLED for item in result.items)
    assert result.still_open() == []


async def test_cancel_all_never_marks_a_still_open_order_cancelled(
    harness: ContractHarness,
) -> None:
    """A still-open order in the result cannot have outcome CANCELLED."""
    adapter, session, instrument = _ready(harness)
    near, farther = _resting_buy_prices(instrument, MID)
    await adapter.place_order(session, _limit(harness, instrument, "open-a", near))
    await adapter.place_order(session, _limit(harness, instrument, "open-b", farther))
    result = await adapter.cancel_all(session, instrument)
    open_ids = {
        order.exchange_order_id
        for order in await adapter.get_open_orders(session)
        if order.exchange_order_id is not None
    }
    for item in result.items:
        if item.exchange_order_id in open_ids:
            assert item.outcome is not CancelOutcome.CANCELLED
        if item.outcome is CancelOutcome.CANCELLED:
            assert item.exchange_order_id not in open_ids


async def test_close_position_closes_the_open_size_without_flipping(
    harness: ContractHarness,
) -> None:
    """close_position: reduces only; with quantity None closes the full
    position read at call time; never flips a position; in hedge mode
    requires position_side.
    """
    adapter, session, instrument = _ready(harness)
    await adapter.place_order(session, _intent(harness, instrument, "long"))
    full = _trade_quantity(instrument)
    if _hedge(harness, session.account_ref):
        with pytest.raises(ValidationFailed):
            await adapter.close_position(
                session,
                instrument,
                None,
                harness.client_id("missing-side"),
                None,
                max_slippage_bps=100,
            )
        assert (await adapter.get_positions(session))[0].size == full
    side = _close_side(harness, session.account_ref)
    closed = await adapter.close_position(
        session,
        instrument,
        None,
        harness.client_id("flat"),
        side,
        max_slippage_bps=100,
    )
    assert closed.status is OrderStatus.FILLED
    assert await adapter.get_positions(session) == []
    await adapter.place_order(session, _intent(harness, instrument, "long-again"))
    too_big = full + instrument.lot_size
    with pytest.raises((ValidationFailed, ExchangeRejected)):
        await adapter.close_position(
            session,
            instrument,
            too_big,
            harness.client_id("too-big"),
            side,
            max_slippage_bps=100,
        )
    left = await adapter.get_positions(session)
    assert len(left) == 1
    assert left[0].side is PositionSide.LONG
    assert left[0].size == full


async def test_close_position_can_be_partial_and_hedge_sides_stay_separate(
    harness: ContractHarness,
) -> None:
    """close_position partial: closing less than the full size leaves the
    remainder. In hedge mode, closing the long leaves a short on the same
    instrument untouched.
    """
    adapter, session, instrument = _ready(harness)
    full = _trade_quantity(instrument)
    half = full / 2
    await adapter.place_order(session, _intent(harness, instrument, "long", quantity=full))
    if _hedge(harness, session.account_ref):
        await adapter.place_order(
            session,
            _intent(harness, instrument, "short", quantity=full, order_side=OrderSide.SELL),
        )
    side = _close_side(harness, session.account_ref)
    closed = await adapter.close_position(
        session,
        instrument,
        half,
        harness.client_id("partial-close"),
        side,
        max_slippage_bps=100,
    )
    assert closed.status is OrderStatus.FILLED
    sizes = {item.side: item.size for item in await adapter.get_positions(session)}
    assert sizes[PositionSide.LONG] == half
    if _hedge(harness, session.account_ref):
        assert sizes[PositionSide.SHORT] == full


async def test_close_position_without_a_slippage_cap_follows_the_venue_style(
    harness: ContractHarness,
) -> None:
    """A close with max_slippage_bps None is accepted by venues that ignore
    the cap and refused, with zero sends, by venues that require it.
    """
    adapter, session, instrument = _ready(harness)
    await adapter.place_order(session, _intent(harness, instrument, "open-no-slip"))
    full = _trade_quantity(instrument)
    side = _close_side(harness, session.account_ref)
    close_id = harness.client_id("close-no-slip")
    if adapter.capabilities.market_order_style is MarketOrderStyle.IOC_LIMIT_WITH_SLIPPAGE:
        with pytest.raises(ValidationFailed):
            await adapter.close_position(
                session,
                instrument,
                None,
                close_id,
                side,
                max_slippage_bps=None,
            )
        left = await adapter.get_positions(session)
        assert len(left) == 1
        assert left[0].size == full
        assert await adapter.get_order_by_client_id(session, instrument, close_id) is None
        return
    closed = await adapter.close_position(
        session,
        instrument,
        None,
        close_id,
        side,
        max_slippage_bps=None,
    )
    assert closed.status is OrderStatus.FILLED
    assert await adapter.get_positions(session) == []


async def test_reduce_only_that_does_not_reduce_is_rejected(harness: ContractHarness) -> None:
    """reduce-only: an order that would not reduce the position is rejected,
    never silently turned into an opening order.
    """
    adapter, session, instrument = _ready(harness)
    full = _trade_quantity(instrument)
    with pytest.raises((ValidationFailed, ExchangeRejected)):
        await adapter.place_order(
            session,
            _intent(harness, instrument, "naked", order_side=OrderSide.SELL, reduce_only=True),
        )
    assert await adapter.get_positions(session) == []
    assert (
        await adapter.get_order_by_client_id(session, instrument, harness.client_id("naked"))
        is None
    )
    await adapter.place_order(session, _intent(harness, instrument, "open", quantity=full))
    before = _position_key(await adapter.get_positions(session))
    with pytest.raises((ValidationFailed, ExchangeRejected)):
        await adapter.place_order(
            session,
            _intent(harness, instrument, "wrong-way", order_side=OrderSide.BUY, reduce_only=True),
        )
    assert _position_key(await adapter.get_positions(session)) == before
    with pytest.raises((ValidationFailed, ExchangeRejected)):
        await adapter.place_order(
            session,
            _intent(
                harness,
                instrument,
                "too-big",
                order_side=OrderSide.SELL,
                reduce_only=True,
                quantity=full + instrument.lot_size,
            ),
        )
    assert _position_key(await adapter.get_positions(session)) == before
    assert (
        await adapter.get_order_by_client_id(
            session, instrument, harness.client_id("wrong-way")
        )
        is None
    )
    assert (
        await adapter.get_order_by_client_id(session, instrument, harness.client_id("too-big"))
        is None
    )


@pytest.mark.needs_faults
async def test_open_orders_fills_and_positions_are_complete(harness: ContractHarness) -> None:
    """get_open_orders, get_fills and get_positions are complete after a mix
    of placed, partly filled, filled and cancelled orders.
    """
    adapter, session, instrument = _ready(harness)
    full = _trade_quantity(instrument)
    half = full / 2
    filled_order = await adapter.place_order(
        session, _intent(harness, instrument, "filled", quantity=full)
    )
    _faults(harness).arm_partial_fill("place_order", Decimal("0.5"))
    partial = await adapter.place_order(
        session, _limit(harness, instrument, "partial", MID, quantity=full)
    )
    assert partial.status is OrderStatus.PARTIALLY_FILLED
    near, farther = _resting_buy_prices(instrument, MID)
    await adapter.place_order(
        session, _limit(harness, instrument, "resting", near, quantity=full)
    )
    await adapter.place_order(
        session, _limit(harness, instrument, "dropped", farther, quantity=full)
    )
    await adapter.cancel_order(session, instrument, harness.client_id("dropped"))
    open_ids = {order.client_order_id for order in await adapter.get_open_orders(session)}
    assert open_ids == {harness.client_id("partial"), harness.client_id("resting")}
    fills = await adapter.get_fills(session, _since())
    by_client: dict[str, list[Decimal]] = {}
    filled_id = harness.client_id("filled")
    partial_id = harness.client_id("partial")
    for fill in fills:
        if _fill_matches_order(fill, filled_id, filled_order.exchange_order_id):
            by_client.setdefault(filled_id, []).append(fill.quantity)
        elif _fill_matches_order(fill, partial_id, partial.exchange_order_id):
            by_client.setdefault(partial_id, []).append(fill.quantity)
        else:
            raise AssertionError("fill does not match a placed order")
    assert by_client == {
        filled_id: [full],
        partial_id: [half],
    }
    positions = await adapter.get_positions(session)
    assert len(positions) == 1
    assert positions[0].side is PositionSide.LONG
    assert positions[0].size == full + half


async def test_returned_numbers_are_decimals(harness: ContractHarness) -> None:
    """Money: every numeric field returned is Decimal (walk the returned
    models and assert no float anywhere).
    """
    from pydantic import BaseModel

    def reject_floats(value: object, path: str) -> None:
        if isinstance(value, float):
            raise AssertionError(f"float at {path}")
        if isinstance(value, BaseModel):
            for name in type(value).model_fields:
                reject_floats(getattr(value, name), f"{path}.{name}")
            return
        if isinstance(value, dict):
            for key, item in value.items():
                reject_floats(item, f"{path}.{key}")
            return
        if isinstance(value, (list, tuple, set, frozenset)):
            for index, item in enumerate(value):
                reject_floats(item, f"{path}[{index}]")

    adapter, session, instrument = _ready(harness)
    order = await adapter.place_order(session, _intent(harness, instrument, "money"))
    reject_floats(order, "order")
    reject_floats(await adapter.get_balances(session), "balances")
    reject_floats(await adapter.get_positions(session), "positions")
    reject_floats(await adapter.get_open_orders(session), "open")
    reject_floats(await adapter.get_fills(session, _since()), "fills")
    reject_floats(await adapter.list_instruments(session), "instruments")
    reject_floats(await adapter.get_funding_payments(session, _since()), "funding")
    reject_floats(adapter.capabilities, "capabilities")


async def test_get_leverage_returns_a_leverage_setting(harness: ContractHarness) -> None:
    """get_leverage returns a LeverageSetting with a whole leverage and a margin mode."""
    adapter, session, instrument = _ready(harness)
    setting = await adapter.get_leverage(session, instrument)
    assert setting.leverage >= 1
    assert setting.margin_mode in {MarginMode.CROSS, MarginMode.ISOLATED}


async def test_get_leverage_matches_set_leverage(harness: ContractHarness) -> None:
    """After set_leverage, get_leverage reports the same leverage and margin mode."""
    adapter, session, instrument = _ready(harness)
    chosen = _leverage(instrument)
    await adapter.set_leverage(session, instrument, chosen, MarginMode.CROSS)
    setting = await adapter.get_leverage(session, instrument)
    assert setting.leverage == chosen
    assert setting.margin_mode is MarginMode.CROSS


async def test_get_leverage_rejects_a_foreign_instrument(harness: ContractHarness) -> None:
    """get_leverage refuses an instrument that does not belong to this adapter."""
    adapter, session, instrument = _ready(harness)
    foreign = instrument.model_copy(update={"exchange_code": "other-venue"})
    with pytest.raises(TradingError):
        await adapter.get_leverage(session, foreign)


async def test_leverage_above_the_maximum_is_rejected(harness: ContractHarness) -> None:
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
async def test_leverage_and_tp_sl_do_not_succeed_when_unclear(harness: ContractHarness) -> None:
    """set_leverage and set_tp_sl never return success on an unclear result."""
    for method_name, operation, caller in (
        (
            "arm_timeout_before_send",
            "set_leverage",
            lambda adapter, session, instrument: adapter.set_leverage(
                session, instrument, _leverage(instrument), MarginMode.CROSS
            ),
        ),
        (
            "arm_timeout_after_send",
            "set_leverage",
            lambda adapter, session, instrument: adapter.set_leverage(
                session, instrument, _leverage(instrument), MarginMode.CROSS
            ),
        ),
        (
            "arm_timeout_before_send",
            "set_tp_sl",
            lambda adapter, session, instrument: adapter.set_tp_sl(
                session,
                instrument,
                MID + instrument.tick_size,
                MID - instrument.tick_size,
            ),
        ),
        (
            "arm_timeout_after_send",
            "set_tp_sl",
            lambda adapter, session, instrument: adapter.set_tp_sl(
                session,
                instrument,
                MID + instrument.tick_size,
                MID - instrument.tick_size,
            ),
        ),
    ):
        adapter, session, instrument = _ready(harness)
        getattr(_faults(harness), method_name)(operation)
        expected_errors: tuple[type[TradingError], ...]
        if method_name == "arm_timeout_before_send":
            expected_errors = (UnknownOutcome, ExchangeDown)
        else:
            expected_errors = (UnknownOutcome,)
        with pytest.raises(expected_errors):
            await caller(adapter, session, instrument)


@pytest.mark.needs_faults
async def test_private_stream_reports_activity_and_a_gap(harness: ContractHarness) -> None:
    """subscribe_private yields only real events produced by activity, and a
    forced disconnect yields ConnectionEvent RECONNECTED_WITH_GAP; after the
    gap, get_open_orders and get_fills still show the truth.
    """
    adapter, session, instrument = _ready(harness)
    near, _farther = _resting_buy_prices(instrument, MID)
    full = _trade_quantity(instrument)
    await adapter.place_order(session, _limit(harness, instrument, "rest", near, quantity=full))
    _faults(harness).disconnect_with_gap()
    events = await _read_stream(adapter, session)
    order_ids = [event.order.client_order_id for event in events if isinstance(event, OrderUpdate)]
    assert order_ids == [harness.client_id("rest")]
    assert not any(isinstance(event, FillEvent) for event in events)
    gaps = [event for event in events if isinstance(event, ConnectionEvent)]
    assert len(gaps) == 1
    assert gaps[0].kind is ConnectionEventKind.RECONNECTED_WITH_GAP
    _hidden(harness, gaps[0].message)
    open_ids = {order.client_order_id for order in await adapter.get_open_orders(session)}
    assert open_ids == {harness.client_id("rest")}
    assert await adapter.get_fills(session, _since()) == []


@pytest.mark.needs_faults
async def test_dropped_events_stream_still_shows_the_fill(harness: ContractHarness) -> None:
    """After a fill, disconnect_with_gap(drop_events=True) yields only the gap,
    while open orders, fills and positions still show that fill.
    """
    adapter, session, instrument = _ready(harness)
    near, _farther = _resting_buy_prices(instrument, MID)
    full = _trade_quantity(instrument)
    placed = await adapter.place_order(
        session, _limit(harness, instrument, "will-fill", near, quantity=full)
    )
    harness.set_market(instrument.canonical_symbol, near, SPREAD)
    _faults(harness).disconnect_with_gap(drop_events=True)
    events = await _read_stream(adapter, session, limit=5)
    assert len(events) == 1
    assert isinstance(events[0], ConnectionEvent)
    assert events[0].kind is ConnectionEventKind.RECONNECTED_WITH_GAP
    assert await adapter.get_open_orders(session) == []
    fills = await adapter.get_fills(session, _since())
    assert fills
    assert all(
        _fill_matches_order(fill, harness.client_id("will-fill"), placed.exchange_order_id)
        for fill in fills
    )
    assert fills[0].quantity == full
    positions = await adapter.get_positions(session)
    assert len(positions) == 1
    assert positions[0].side is PositionSide.LONG
    assert positions[0].size == full


async def test_aclose_blocks_later_calls_and_can_be_repeated(harness: ContractHarness) -> None:
    """aclose: after aclose, further calls raise a TradingError and a second
    aclose does not raise. place_order also raises and creates nothing.
    """
    adapter, session, instrument = _ready(harness)
    await adapter.aclose()
    await adapter.aclose()
    with pytest.raises(TradingError):
        await adapter.ping(session)
    with pytest.raises(TradingError):
        await adapter.place_order(session, _intent(harness, instrument, "after-close"))


async def test_accounts_stay_isolated_under_concurrent_orders(harness: ContractHarness) -> None:
    """Concurrency: place orders for two different accounts at the same time
    with asyncio.gather; each account sees only its own orders, fills and
    balances.
    """
    adapter, _session, instrument = _ready(harness)

    async def place(account: str, client: str) -> ExchangeOrder:
        return await adapter.place_order(
            harness.make_session(account), _intent(harness, instrument, client)
        )

    placed_a, placed_b = await asyncio.gather(place("A", "a-1"), place("B", "b-1"))
    session_a = harness.make_session("A")
    session_b = harness.make_session("B")
    a1 = harness.client_id("a-1")
    b1 = harness.client_id("b-1")
    assert await adapter.get_order_by_client_id(session_a, instrument, a1) is not None
    assert await adapter.get_order_by_client_id(session_a, instrument, b1) is None
    assert await adapter.get_order_by_client_id(session_b, instrument, b1) is not None
    assert await adapter.get_order_by_client_id(session_b, instrument, a1) is None
    fills_a = await adapter.get_fills(session_a, _since())
    fills_b = await adapter.get_fills(session_b, _since())
    assert fills_a
    assert fills_b
    assert all(_fill_matches_order(fill, a1, placed_a.exchange_order_id) for fill in fills_a)
    assert all(_fill_matches_order(fill, b1, placed_b.exchange_order_id) for fill in fills_b)
    balances_a = await adapter.get_balances(session_a)
    balances_b = await adapter.get_balances(session_b)
    assert {row.account_ref for row in balances_a} == {"A"}
    assert {row.account_ref for row in balances_b} == {"B"}


@pytest.mark.needs_faults
async def test_one_account_trades_while_the_other_is_delayed(harness: ContractHarness) -> None:
    """Account B's order completes while A's delayed order is still waiting.
    Open orders, positions, fills and balances stay per account, and B is
    unchanged by A's trade.
    """
    adapter, _session, instrument = _ready(harness)
    injector = _faults(harness)
    injector.arm_delay("place_order", Decimal("1"), account_ref="A")
    session_a = harness.make_session("A")
    session_b = harness.make_session("B")

    async def place(session: AdapterSession, client: str) -> ExchangeOrder:
        return await adapter.place_order(session, _intent(harness, instrument, client))

    waiting = asyncio.create_task(place(session_a, "a-wait"))
    await injector.wait_until_delay_started("place_order")
    placed_b = await place(session_b, "b-done")
    before = (
        _position_key(await adapter.get_positions(session_b)),
        [
            (row.asset, row.equity, row.available_margin, row.used_margin)
            for row in await adapter.get_balances(session_b)
        ],
    )
    injector.release_delays()
    placed_a = await waiting
    after = (
        _position_key(await adapter.get_positions(session_b)),
        [
            (row.asset, row.equity, row.available_margin, row.used_margin)
            for row in await adapter.get_balances(session_b)
        ],
    )
    assert after == before
    assert {order.client_order_id for order in await adapter.get_open_orders(session_a)} == set()
    assert {order.client_order_id for order in await adapter.get_open_orders(session_b)} == set()
    fills_a = await adapter.get_fills(session_a, _since())
    fills_b = await adapter.get_fills(session_b, _since())
    assert fills_a
    assert fills_b
    assert all(
        _fill_matches_order(fill, harness.client_id("a-wait"), placed_a.exchange_order_id)
        for fill in fills_a
    )
    assert all(
        _fill_matches_order(fill, harness.client_id("b-done"), placed_b.exchange_order_id)
        for fill in fills_b
    )
    assert {row.account_ref for row in await adapter.get_balances(session_a)} == {"A"}
    assert {row.account_ref for row in await adapter.get_balances(session_b)} == {"B"}
    assert _position_key(await adapter.get_positions(session_a)) != ()


@pytest.mark.needs_faults
@pytest.mark.parametrize(("faulted", "leading"), [("B", "A"), ("A", "B")])
async def test_a_fault_for_one_account_does_not_affect_the_other(
    harness: ContractHarness,
    faulted: str,
    leading: str,
) -> None:
    """Concurrency: a fault armed for one account does not affect the other."""
    adapter, _session, instrument = _ready(harness)
    _faults(harness).arm_reject("place_order", account_ref=faulted)
    other = "A" if faulted == "B" else "B"

    async def place(account: str, client: str) -> object:
        try:
            return await adapter.place_order(
                harness.make_session(account),
                _intent(harness, instrument, client),
            )
        except TradingError as exc:
            return exc

    trailing = faulted if leading != faulted else other
    first, second = await asyncio.gather(
        place(leading, f"{leading}-ok"),
        place(trailing, f"{trailing}-try"),
    )
    by_account = {leading: first, trailing: second}
    assert getattr(by_account[other], "status", None) is OrderStatus.FILLED
    assert isinstance(by_account[faulted], ExchangeRejected)
    faulted_session = harness.make_session(faulted)
    other_session = harness.make_session(other)
    missing = await adapter.get_order_by_client_id(
        faulted_session,
        instrument,
        harness.client_id(f"{faulted}-try"),
    )
    assert missing is None
    other_order = by_account[other]
    other_fills = await adapter.get_fills(other_session, _since())
    assert other_fills
    assert all(
        _fill_matches_order(
            fill,
            harness.client_id(f"{other}-ok"),
            getattr(other_order, "exchange_order_id", None),
        )
        for fill in other_fills
    )
    assert await adapter.get_fills(faulted_session, _since()) == []


async def test_harness_instruments_match_the_adapter(harness: ContractHarness) -> None:
    """Every instrument the harness offers is listed by the adapter with the same rules."""
    adapter, session, _instrument_row = _ready(harness)
    listed = {
        item.canonical_symbol: item for item in await adapter.list_instruments(session)
    }
    offered = harness.instruments()
    assert offered
    for instrument in offered:
        found = listed[instrument.canonical_symbol]
        assert found.tick_size == instrument.tick_size
        assert found.lot_size == instrument.lot_size
        assert found.min_notional == instrument.min_notional
        assert found.max_leverage == instrument.max_leverage
        assert found.contract_multiplier == instrument.contract_multiplier


def test_fake_harness_provides_a_fault_injector(harness: ContractHarness) -> None:
    """The fake harness provides a fault injector, so a skip cannot hide the fake's coverage."""
    if not harness.name.startswith("fake"):
        pytest.skip("this check is only for the fake harness")
    assert harness.name.startswith("fake")
    assert harness.fault_injector is not None
    assert harness.fault_injector.supported_kinds()


async def test_withdrawal_permission_is_rejected(harness: ContractHarness) -> None:
    """A session marked with withdrawal permission is not accepted."""
    session = harness.make_session_with_withdrawal_permission()
    if session is None:
        pytest.skip("this harness cannot mark a withdrawal permission")
    adapter = harness.make_adapter()
    check = await adapter.validate_credentials(session)
    assert check.ok is False
    assert check.withdrawal_permission_detected is True
    reported = " ".join([repr(check), str(check), check.model_dump_json()])
    _hidden(harness, reported)


async def test_insufficient_margin_creates_nothing(harness: ContractHarness) -> None:
    """A large order on a small balance raises InsufficientMargin and creates nothing."""
    adapter, session, instrument = _ready(harness)
    quantity = _trade_quantity(instrument)
    leverage = _leverage(instrument)
    required = quantity * MID * instrument.contract_multiplier / Decimal(leverage)
    harness.seed_account(session.account_ref, required / 2)
    with pytest.raises(InsufficientMargin):
        await adapter.place_order(
            session, _intent(harness, instrument, "too-large", quantity=quantity)
        )
    assert (
        await adapter.get_order_by_client_id(
            session, instrument, harness.client_id("too-large")
        )
        is None
    )
    assert await adapter.get_positions(session) == []


async def test_take_profit_on_the_intent_follows_the_venue_style(
    harness: ContractHarness,
) -> None:
    """Take-profit or stop-loss on an OrderIntent raises ValidationFailed
    unless capabilities.tp_sl_style is ATTACHED_TO_ORDER.
    """
    adapter, session, instrument = _ready(harness)
    intent = _intent(
        harness,
        instrument,
        "protected",
        take_profit=_on_tick(instrument, MID + instrument.tick_size),
        stop_loss=_on_tick(instrument, MID - instrument.tick_size),
    )
    if adapter.capabilities.tp_sl_style is not TpSlStyle.ATTACHED_TO_ORDER:
        with pytest.raises(ValidationFailed):
            await adapter.place_order(session, intent)
        assert (
            await adapter.get_order_by_client_id(
                session, instrument, harness.client_id("protected")
            )
            is None
        )
        return
    placed = await adapter.place_order(session, intent)
    assert placed.client_order_id == harness.client_id("protected")


async def test_post_only_cross_is_rejected(harness: ContractHarness) -> None:
    """An ALO limit order that would cross is rejected."""
    adapter, session, instrument = _ready(harness)
    if TimeInForce.ALO not in adapter.capabilities.supported_time_in_force:
        pytest.skip("this venue does not offer post-only orders")
    with pytest.raises((ExchangeRejected, ValidationFailed)):
        await adapter.place_order(
            session,
            _limit(harness, instrument, "cross", MID, time_in_force=TimeInForce.ALO),
        )
    assert (
        await adapter.get_order_by_client_id(session, instrument, harness.client_id("cross"))
        is None
    )
    assert await adapter.get_positions(session) == []


async def test_orders_and_fills_carry_instrument_and_side(harness: ContractHarness) -> None:
    """Orders and fills use the instrument's canonical symbol and the order side."""
    adapter, session, instrument = _ready(harness)
    placed = await adapter.place_order(session, _intent(harness, instrument, "labelled"))
    assert placed.instrument_symbol == instrument.canonical_symbol
    assert placed.order_side is OrderSide.BUY
    found = await adapter.get_order_by_client_id(
        session, instrument, harness.client_id("labelled")
    )
    assert found is not None
    assert found.instrument_symbol == instrument.canonical_symbol
    assert found.order_side is OrderSide.BUY
    fills = [
        fill
        for fill in await adapter.get_fills(session, _since())
        if _fill_matches_order(
            fill, harness.client_id("labelled"), placed.exchange_order_id
        )
    ]
    assert fills
    assert {fill.instrument_symbol for fill in fills} == {instrument.canonical_symbol}
    assert {fill.order_side for fill in fills} == {OrderSide.BUY}


def test_balance_available_margin_may_be_missing() -> None:
    """None means the venue did not report available margin. A float is rejected."""
    missing = Balance.model_validate(
        {
            "account_ref": "acct-1",
            "asset": "USDC",
            "equity": "10",
            "used_margin": "0",
        }
    )
    assert missing.available_margin is None
    explicit = Balance.model_validate(
        {
            "account_ref": "acct-1",
            "asset": "USDC",
            "equity": "10",
            "available_margin": None,
            "used_margin": "0",
        }
    )
    assert explicit.available_margin is None
    with pytest.raises(ValidationError):
        Balance.model_validate(
            {
                "account_ref": "acct-1",
                "asset": "USDC",
                "equity": "10",
                "available_margin": 1.5,
                "used_margin": "0",
            }
        )


async def test_order_lookup_by_venue_id_finds_the_placed_order(
    harness: ContractHarness,
) -> None:
    """get_order_by_venue_id returns the placed order, and each fill carries that id."""
    adapter, session, instrument = _ready(harness)
    placed = await adapter.place_order(session, _intent(harness, instrument, "by-venue"))
    assert placed.exchange_order_id is not None
    found = await adapter.get_order_by_venue_id(session, instrument, placed.exchange_order_id)
    assert found is not None
    assert found.exchange_order_id == placed.exchange_order_id
    assert found.client_order_id == harness.client_id("by-venue")
    fills = [
        fill
        for fill in await adapter.get_fills(session, _since())
        if _fill_matches_order(
            fill, harness.client_id("by-venue"), placed.exchange_order_id
        )
    ]
    assert fills
    assert {fill.exchange_order_id for fill in fills} == {placed.exchange_order_id}


async def test_missing_venue_order_lookup_returns_none(harness: ContractHarness) -> None:
    """None means the venue reports no such order. It is not proof the order was not placed."""
    adapter, session, instrument = _ready(harness)
    assert await adapter.get_order_by_venue_id(session, instrument, "9000000000001") is None


_SUITE_CLIENT_LABELS = frozenset(
    {
        "missing",
        "faulted",
        "to-cancel",
        "open-for-close",
        "close-fault",
        "slow",
        "same",
        "bad-lot",
        "race",
        "nope",
        "after",
        "before",
        "rest-once",
        "open",
        "close-once",
        "live",
        "never",
        "hidden",
        "done",
        "a",
        "b",
        "long",
        "missing-side",
        "flat",
        "long-again",
        "too-big",
        "short",
        "partial-close",
        "open-no-slip",
        "close-no-slip",
        "naked",
        "wrong-way",
        "filled",
        "partial",
        "resting",
        "dropped",
        "money",
        "rest",
        "will-fill",
        "after-close",
        "a-1",
        "b-1",
        "a-wait",
        "b-done",
        "A-ok",
        "B-ok",
        "A-try",
        "B-try",
        "too-large",
        "protected",
        "cross",
        "labelled",
        "by-venue",
        "not-sent",
    }
)
_SHORT_ID = TypeAdapter(ShortId)


def test_harness_client_id_is_a_stable_short_id(harness: ContractHarness) -> None:
    """client_id returns a valid ShortId, stays the same for one label, and is injective."""
    mapped: dict[str, str] = {}
    for label in sorted(_SUITE_CLIENT_LABELS):
        first = harness.client_id(label)
        second = harness.client_id(label)
        assert first == second
        _SHORT_ID.validate_python(first)
        mapped[label] = first
    assert len(set(mapped.values())) == len(mapped)


def test_trading_harness_is_not_skipped_for_supported_operations(
    harness: ContractHarness,
) -> None:
    """Skip a mapped test only when the adapter is read-only or lacks a required capability."""
    caps = harness.make_adapter().capabilities
    for required in _TEST_CAPABILITIES.values():
        missing = any(
            (name != "trading" and getattr(caps, name) is False) for name in required
        )
        expected_skip = caps.read_only or missing
        assert skips_because_unsupported(caps, required) is expected_skip
    if harness.name.startswith("fake"):
        for required in _TEST_CAPABILITIES.values():
            assert skips_because_unsupported(caps, required) is False


def test_every_trading_test_has_a_capability_mapping() -> None:
    """Tripwire: every trading test is mapped, and every mapping names a real test."""
    import tests.exchanges.contract.test_contract as module

    defined = {
        name
        for name, value in inspect.getmembers(module, inspect.isfunction)
        if name.startswith("test_")
    }
    missing = sorted(_TRADING_TESTS - set(_TEST_CAPABILITIES))
    extra = sorted(set(_TEST_CAPABILITIES) - _TRADING_TESTS)
    unknown = sorted(_TRADING_TESTS - defined)
    assert missing == []
    assert extra == []
    assert unknown == []
    unmapped: list[str] = []
    for name in sorted(defined):
        if name in _TRADING_TESTS or name in _SOURCE_SCAN_ALLOWLIST:
            continue
        source = inspect.getsource(getattr(module, name))
        if any(marker in source for marker in _TRADING_SOURCE_MARKERS):
            unmapped.append(name)
    assert unmapped == []


class _ReadOnlyStub(ExchangeAdapter):
    """Test-only adapter. It does not trade and it does not invent market data."""

    @property
    def exchange_code(self) -> str:
        return "readonly"

    @property
    def capabilities(self) -> ExchangeCapabilities:
        return ExchangeCapabilities.model_validate(
            {
                "exchange_code": "readonly",
                "supported_order_types": [OrderType.LIMIT],
                "supported_time_in_force": [TimeInForce.GTC],
                "supports_reduce_only": False,
                "supports_post_only": False,
                "tp_sl_style": TpSlStyle.NONE,
                "position_modes": [PositionMode.ONE_WAY],
                "margin_modes": [MarginMode.CROSS],
                "supports_leverage_per_side": False,
                "supports_client_order_id": True,
                "supports_order_lookup_by_client_id": True,
                "supports_private_stream": False,
                "supports_close_position": False,
                "max_orders_per_batch": 1,
                "has_testnet": True,
                "market_order_style": MarketOrderStyle.NATIVE_MARKET,
                "enforce_price_tick_in_engine": True,
                "credential_style": CredentialStyle.AGENT_WALLET,
                "withdrawal_permission_detectable": False,
                "requires_kyc_for_trading": False,
                "read_only": True,
                "matrix_reviewed_on": "2020-01-15",
                "notes": "test-only read-only stub",
            }
        )

    @property
    def rate_limits(self) -> RateLimitConfig:
        return RateLimitConfig(policies=[], default_request_weights={})

    async def validate_credentials(self, session: AdapterSession) -> CredentialCheck:
        raise NotSupported("validate_credentials")

    async def ping(self, session: AdapterSession) -> None:
        return None

    async def list_instruments(self, session: AdapterSession) -> list[Instrument]:
        return []

    async def get_balances(self, session: AdapterSession) -> list[Balance]:
        return []

    async def get_positions(self, session: AdapterSession) -> list[Position]:
        return []

    async def get_open_orders(self, session: AdapterSession) -> list[ExchangeOrder]:
        return []

    async def get_order_by_client_id(
        self,
        session: AdapterSession,
        instrument: Instrument,
        client_order_id: str,
    ) -> ExchangeOrder | None:
        return None

    async def get_order_by_venue_id(
        self,
        session: AdapterSession,
        instrument: Instrument,
        venue_order_id: str,
    ) -> ExchangeOrder | None:
        return None

    async def get_fills(self, session: AdapterSession, since: datetime) -> list[Fill]:
        return []

    async def get_funding_payments(
        self,
        session: AdapterSession,
        since: datetime,
    ) -> list[FundingPayment]:
        return []

    async def place_order(self, session: AdapterSession, intent: OrderIntent) -> ExchangeOrder:
        raise NotSupported("place_order")

    async def cancel_order(
        self,
        session: AdapterSession,
        instrument: Instrument,
        client_order_id: str,
    ) -> ExchangeOrder:
        raise NotSupported("cancel_order")

    async def cancel_all(
        self,
        session: AdapterSession,
        instrument: Instrument | None,
    ) -> CancelAllResult:
        raise NotSupported("cancel_all")

    async def close_position(
        self,
        session: AdapterSession,
        instrument: Instrument,
        quantity: Decimal | None,
        client_order_id: str,
        position_side: PositionSide | None = None,
        max_slippage_bps: int | None = None,
    ) -> ExchangeOrder:
        del max_slippage_bps
        raise NotSupported("close_position")

    async def set_leverage(
        self,
        session: AdapterSession,
        instrument: Instrument,
        leverage: int,
        margin_mode: MarginMode,
    ) -> None:
        raise NotSupported("set_leverage")

    async def set_tp_sl(
        self,
        session: AdapterSession,
        instrument: Instrument,
        take_profit: Decimal | None,
        stop_loss: Decimal | None,
        tp_client_order_id: str | None = None,
        sl_client_order_id: str | None = None,
    ) -> list[ExchangeOrder]:
        raise NotSupported("set_tp_sl")

    async def subscribe_private(self, session: AdapterSession) -> AsyncIterator[AccountEvent]:
        raise NotSupported("subscribe_private")
        yield  # pragma: no cover

    async def aclose(self) -> None:
        return None

    def map_error(self, exc: Exception) -> TradingError:
        if isinstance(exc, TradingError):
            return exc
        return TradingError("unrecognised exchange failure")


async def test_read_only_stub_writes_raise_not_supported() -> None:
    """A read-only adapter refuses every write, and only those tests are skipped."""
    adapter = _ReadOnlyStub()
    assert adapter.capabilities.read_only is True
    assert skips_because_unsupported(adapter.capabilities, frozenset({"trading"})) is True
    assert skips_because_read_only(adapter.capabilities.read_only, True) is True
    assert skips_because_read_only(adapter.capabilities.read_only, False) is False
    session = AdapterSession(
        account_ref="acct-1",
        exchange_code="readonly",
        environment=ExchangeEnvironment.TESTNET,
        secrets={},
    )
    instrument = Instrument.model_validate(
        {
            "canonical_symbol": "BTC-USD",
            "exchange_code": "readonly",
            "venue_symbol": "BTC",
            "tick_size": "0.1",
            "lot_size": "0.001",
            "min_notional": "0",
            "max_leverage": 5,
            "contract_multiplier": "1",
            "margin_asset": "USDC",
            "api_tradable": True,
        }
    )
    labels = FakeHarness()
    intent = _intent(labels, instrument, "not-sent")

    async def _expect(operation: str, call: Awaitable[object]) -> None:
        with pytest.raises(NotSupported) as caught:
            await call
        assert caught.value.operation == operation
        assert caught.value.message == f"{operation} is not supported"

    await _expect("place_order", adapter.place_order(session, intent))
    await _expect(
        "cancel_order",
        adapter.cancel_order(session, instrument, labels.client_id("not-sent")),
    )
    await _expect("cancel_all", adapter.cancel_all(session, instrument))
    await _expect(
        "close_position",
        adapter.close_position(
            session,
            instrument,
            None,
            labels.client_id("not-sent"),
            max_slippage_bps=100,
        ),
    )
    await _expect(
        "set_leverage",
        adapter.set_leverage(session, instrument, 2, MarginMode.CROSS),
    )
    await _expect("set_tp_sl", adapter.set_tp_sl(session, instrument, None, None))
    with pytest.raises(NotSupported) as caught:
        async for _event in adapter.subscribe_private(session):
            pass
    assert caught.value.operation == "subscribe_private"
    assert caught.value.message == "subscribe_private is not supported"
