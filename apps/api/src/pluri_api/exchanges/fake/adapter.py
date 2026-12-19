"""SIMULATED EXCHANGE ADAPTER. EVERY FIGURE IT RETURNS IS FAKE AND NOT MARKET DATA.

Reduce-only orders that do not reduce an existing position, or that are larger
than that position, are rejected. They are never clipped.

NOT SIMULATED
- no order book depth (market orders fill any size at the best bid or ask)
- no liquidation
- no funding payments (get_funding_payments returns an empty list)
- unrealized PnL is not included in available margin
- fees do not reduce available margin before they are charged
- prices never move unless set_price is called
"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import wraps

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
    RateLimitScope,
    TimeInForce,
    TpSlStyle,
)
from pluri_api.domain.errors import (
    AuthFailed,
    ExchangeDown,
    ExchangeRejected,
    InsufficientMargin,
    RateLimited,
    TradingError,
    UnknownOutcome,
    ValidationFailed,
)
from pluri_api.domain.models import (
    Balance,
    CancelAllItem,
    CancelAllResult,
    ExchangeOrder,
    Fill,
    FundingPayment,
    Instrument,
    LeverageSetting,
    OrderIntent,
    Position,
)
from pluri_api.domain.money import round_down_to_step, round_price_to_tick
from pluri_api.exchanges.base import CredentialCheck, ExchangeAdapter
from pluri_api.exchanges.capabilities import ExchangeCapabilities
from pluri_api.exchanges.events import (
    AccountEvent,
    BalanceUpdate,
    ConnectionEvent,
    FillEvent,
    OrderUpdate,
    PositionUpdate,
)
from pluri_api.exchanges.fake.faults import Fault, FaultKind, FaultPlan
from pluri_api.exchanges.rate_limits import RateLimitConfig, RateLimitPolicy
from pluri_api.exchanges.session import AdapterSession

_OPEN = frozenset({OrderStatus.OPEN, OrderStatus.PARTIALLY_FILLED})


class _SimulatedTimeout(Exception):
    """Low-level simulated timeout. map_error turns this into UnknownOutcome."""


def _translate(method):  # type: ignore[no-untyped-def]
    @wraps(method)
    async def wrapper(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        try:
            return await method(self, *args, **kwargs)
        except asyncio.CancelledError:
            raise
        except TradingError:
            raise
        except (_SimulatedTimeout, TimeoutError, ConnectionError) as exc:
            raise self.map_error(exc) from exc
        except Exception as exc:
            raise AssertionError("fake adapter bug") from exc

    return wrapper


@dataclass
class _Quote:
    bid: Decimal
    ask: Decimal

    @property
    def mid(self) -> Decimal:
        return (self.bid + self.ask) / 2


@dataclass
class _Position:
    instrument: Instrument
    side: PositionSide
    size: Decimal
    entry: Decimal
    leverage: int
    margin_mode: MarginMode


@dataclass
class _Order:
    client_order_id: str
    instrument: Instrument
    side: OrderSide
    order_type: OrderType
    time_in_force: TimeInForce
    quantity: Decimal
    limit_price: Decimal | None
    reduce_only: bool
    leverage: int
    margin_mode: MarginMode
    exchange_order_id: str
    created_at: datetime
    filled_quantity: Decimal = Decimal("0")
    average_price: Decimal | None = None
    status: OrderStatus = OrderStatus.OPEN


@dataclass
class _Account:
    account_ref: str
    wallet: dict[str, Decimal]
    positions: dict[tuple[str, PositionSide], _Position] = field(default_factory=dict)
    orders: dict[str, _Order] = field(default_factory=dict)
    fills: list[Fill] = field(default_factory=list)
    leverage: dict[str, tuple[int, MarginMode]] = field(default_factory=dict)
    events: list[AccountEvent] = field(default_factory=list)
    attached: dict[str, tuple[Decimal | None, Decimal | None]] = field(default_factory=dict)
    trade_seq: int = 0
    order_seq: int = 0
    stale_left: int = 0


def _default_clock() -> datetime:
    return datetime(2026, 1, 1, tzinfo=UTC)


async def _default_sleep(_seconds: Decimal) -> None:
    return None


def default_instruments() -> list[Instrument]:
    """The labelled instruments the fake offers when a test does not pass its own."""
    symbols = ("FAKE-AAA", "FAKE-BBB", "FAKE-CCC")
    return [
        Instrument.model_validate(
            {
                "canonical_symbol": symbol,
                "exchange_code": "fake",
                "venue_symbol": symbol,
                "tick_size": "0.1",
                "lot_size": "0.001",
                "min_notional": "10",
                "max_leverage": 50,
                "contract_multiplier": "1",
                "margin_asset": "USDC",
                "api_tradable": True,
            }
        )
        for symbol in symbols
    ]


class FakeExchangeAdapter(ExchangeAdapter):
    """In-memory SIMULATED venue. Do not describe its numbers as real."""

    def __init__(
        self,
        *,
        allow_fake: bool,
        position_mode: PositionMode = PositionMode.ONE_WAY,
        initial_balances: dict[str, Decimal] | None = None,
        instruments: list[Instrument] | None = None,
        clock: Callable[[], datetime] | None = None,
        sleep: Callable[[Decimal], Awaitable[None]] | None = None,
        maker_fee_rate: Decimal = Decimal("0"),
        taker_fee_rate: Decimal = Decimal("0"),
        fault_plan: FaultPlan | None = None,
    ) -> None:
        if allow_fake is not True:
            raise RuntimeError("fake exchange requires allow_fake=True")
        self._mode = position_mode
        self._clock = clock or _default_clock
        self._sleep = sleep or _default_sleep
        self._maker_fee = maker_fee_rate
        self._taker_fee = taker_fee_rate
        self._plan = fault_plan or FaultPlan()
        self._prices: dict[str, _Quote] = {}
        self._accounts: dict[str, _Account] = {}
        self._gap = False
        self._drop_events = False
        self._closed = False
        balances = initial_balances or {"USDC": Decimal("100000")}
        self._initial_balances = dict(balances)
        self._instruments = list(instruments) if instruments is not None else default_instruments()
        if not self._instruments:
            raise ValidationFailed("the simulated venue needs at least one instrument")
        for instrument in self._instruments:
            self._check_shape(instrument)
        self._by_symbol = {item.canonical_symbol: item for item in self._instruments}
        self._capabilities = self._build_capabilities()
        self._rate_limits = RateLimitConfig(
            policies=[
                RateLimitPolicy(
                    name="simulated",
                    window_seconds=1,
                    max_weight=100,
                    scope=RateLimitScope.ACCOUNT,
                )
            ],
            default_request_weights={"place_order": 1, "ping": 1},
        )

    @property
    def exchange_code(self) -> str:  # type: ignore[override]
        return "fake"

    @property
    def capabilities(self) -> ExchangeCapabilities:
        return self._capabilities

    @property
    def rate_limits(self) -> RateLimitConfig:
        return self._rate_limits

    def set_price(self, symbol: str, price: Decimal, spread: Decimal = Decimal("0")) -> None:
        """Set a SIMULATED bid and ask. price is the mid. spread is the full width."""
        if not isinstance(price, Decimal) or not isinstance(spread, Decimal):
            raise ValidationFailed("simulated price and spread must be Decimal")
        if symbol not in self._by_symbol:
            raise ValidationFailed("unknown simulated instrument")
        half = spread / 2
        bid = price - half
        ask = price + half
        if bid <= 0 or ask < bid:
            raise ValidationFailed("simulated price is not usable")
        self._prices[symbol] = _Quote(bid=bid, ask=ask)
        for account in self._accounts.values():
            self._match_resting(account, symbol)

    def inject_disconnect(self, drop_events: bool = False) -> None:
        """Ask the next private stream to yield a SIMULATED reconnect gap.

        When drop_events is true, events waiting on the account are discarded
        before the gap marker. Orders, fills and positions stay as they are.
        """
        self._gap = True
        self._drop_events = drop_events

    def map_error(self, exc: Exception) -> TradingError:
        if isinstance(exc, asyncio.CancelledError):
            raise exc
        if isinstance(exc, TradingError):
            return exc
        if isinstance(exc, (TimeoutError, ConnectionError, _SimulatedTimeout)):
            return UnknownOutcome("SIMULATED outcome is unknown")
        return TradingError("unrecognised exchange failure")

    @_translate
    async def validate_credentials(self, session: AdapterSession) -> CredentialCheck:
        self._require_session(session)
        await self._immediate(self._plan.take("validate_credentials", session.account_ref))
        ref = f"fake-{session.account_ref}"[:128]
        if "withdrawal_permission" in session.secrets:
            return CredentialCheck(
                ok=False,
                withdrawal_permission_detected=True,
                permissions=["trade", "withdraw"],
                external_account_ref=ref,
                message="SIMULATED withdrawal permission detected",
            )
        return CredentialCheck(
            ok=True,
            withdrawal_permission_detected=False,
            permissions=["trade"],
            external_account_ref=ref,
            message="SIMULATED credentials accepted",
        )

    @_translate
    async def ping(self, session: AdapterSession) -> None:
        self._require_session(session)
        await self._immediate(self._plan.take("ping", session.account_ref))

    @_translate
    async def list_instruments(self, session: AdapterSession) -> list[Instrument]:
        self._require_session(session)
        await self._immediate(self._plan.take("list_instruments", session.account_ref))
        return list(self._instruments)

    @_translate
    async def get_balances(self, session: AdapterSession) -> list[Balance]:
        self._require_session(session)
        await self._immediate(self._plan.take("get_balances", session.account_ref))
        return self._balances(self._account(session))

    @_translate
    async def get_positions(self, session: AdapterSession) -> list[Position]:
        self._require_session(session)
        await self._immediate(self._plan.take("get_positions", session.account_ref))
        account = self._account(session)
        return [self._position_view(account, pos) for pos in account.positions.values()]

    @_translate
    async def get_open_orders(self, session: AdapterSession) -> list[ExchangeOrder]:
        self._require_session(session)
        await self._immediate(self._plan.take("get_open_orders", session.account_ref))
        account = self._account(session)
        return [
            self._order_view(order)
            for order in account.orders.values()
            if order.status in _OPEN
        ]

    @_translate
    async def get_order_by_client_id(
        self,
        session: AdapterSession,
        instrument: Instrument,
        client_order_id: str,
    ) -> ExchangeOrder | None:
        self._require_session(session)
        account = self._account(session)
        fault = self._plan.take("get_order_by_client_id", session.account_ref)
        await self._immediate(fault)
        order = account.orders.get(client_order_id)
        return self._finish_lookup(account, instrument, fault, order)

    @_translate
    async def get_order_by_venue_id(
        self,
        session: AdapterSession,
        instrument: Instrument,
        venue_order_id: str,
    ) -> ExchangeOrder | None:
        self._require_session(session)
        account = self._account(session)
        fault = self._plan.take("get_order_by_venue_id", session.account_ref)
        await self._immediate(fault)
        order = self._order_for_venue_id(account, venue_order_id)
        return self._finish_lookup(account, instrument, fault, order)

    @_translate
    async def get_fills(self, session: AdapterSession, since: datetime) -> list[Fill]:
        self._require_session(session)
        await self._immediate(self._plan.take("get_fills", session.account_ref))
        start = self._utc(since)
        return [fill for fill in self._account(session).fills if fill.timestamp >= start]

    @_translate
    async def get_funding_payments(
        self,
        session: AdapterSession,
        since: datetime,
    ) -> list[FundingPayment]:
        self._require_session(session)
        await self._immediate(self._plan.take("get_funding_payments", session.account_ref))
        self._utc(since)
        return []

    @_translate
    async def place_order(self, session: AdapterSession, intent: OrderIntent) -> ExchangeOrder:
        return await self._submit(session, intent, "place_order")

    @_translate
    async def cancel_order(
        self,
        session: AdapterSession,
        instrument: Instrument,
        client_order_id: str,
    ) -> ExchangeOrder:
        self._require_session(session)
        account = self._account(session)
        fault = self._plan.take("cancel_order", session.account_ref)
        await self._immediate(fault)
        order = account.orders.get(client_order_id)
        if order is None or order.instrument.canonical_symbol != instrument.canonical_symbol:
            raise ValidationFailed("simulated order does not exist")
        if fault is not None and fault.kind is FaultKind.FILL_BEFORE_CANCEL_RACE:
            if order.status in _OPEN:
                self._fill_remaining(account, order, is_maker=True)
            return self._order_view(order)
        if fault is not None and fault.kind is FaultKind.TIMEOUT_AFTER_SEND:
            self._cancel_if_open(account, order)
            raise self.map_error(_SimulatedTimeout())
        if order.status not in _OPEN:
            return self._order_view(order)
        self._cancel_if_open(account, order)
        return self._order_view(order)

    @_translate
    async def cancel_all(
        self,
        session: AdapterSession,
        instrument: Instrument | None,
    ) -> CancelAllResult:
        self._require_session(session)
        account = self._account(session)
        fault = self._plan.take("cancel_all", session.account_ref)
        await self._immediate(fault)
        if fault is not None and fault.kind is FaultKind.TIMEOUT_BEFORE_SEND:
            raise self.map_error(_SimulatedTimeout())
        chosen = [
            order
            for order in account.orders.values()
            if order.status in _OPEN
            and (
                instrument is None
                or order.instrument.canonical_symbol == instrument.canonical_symbol
            )
        ]
        unclear = fault is not None and fault.kind is FaultKind.TIMEOUT_AFTER_SEND
        conclusive = int(self._clock().timestamp() * 1000) + 18_000 if unclear else None
        items: list[CancelAllItem] = []
        for order in chosen:
            self._cancel_if_open(account, order)
            items.append(
                CancelAllItem.model_validate(
                    {
                        "exchange_order_id": order.exchange_order_id,
                        "client_order_id": order.client_order_id,
                        "instrument": order.instrument,
                        "outcome": CancelOutcome.UNKNOWN if unclear else CancelOutcome.CANCELLED,
                        "conclusive_after_ms": conclusive,
                        "reason": None,
                    }
                )
            )
        return CancelAllResult(items=items, local_unresolved=False)

    @_translate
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
        self._require_session(session)
        account = self._account(session)
        existing = account.orders.get(client_order_id)
        if existing is not None:
            return self._order_view(existing)
        if self._mode is PositionMode.HEDGE and position_side is None:
            raise ValidationFailed("position_side is required in HEDGE mode")
        side = position_side
        if side is None:
            matches = [
                pos
                for pos in account.positions.values()
                if pos.instrument.canonical_symbol == instrument.canonical_symbol
            ]
            if len(matches) != 1:
                raise ValidationFailed("no simulated position to close")
            side = matches[0].side
        pos = account.positions.get((instrument.canonical_symbol, side))
        if pos is None:
            raise ValidationFailed("no simulated position to close")
        close_qty = pos.size if quantity is None else quantity
        order_side = OrderSide.SELL if side is PositionSide.LONG else OrderSide.BUY
        intent = OrderIntent.model_validate(
            {
                "client_order_id": client_order_id,
                "instrument": instrument,
                "order_side": order_side,
                "order_type": OrderType.MARKET,
                "quantity": close_qty,
                "limit_price": None,
                "time_in_force": TimeInForce.IOC,
                "reduce_only": True,
            }
        )
        return await self._submit(session, intent, "close_position")

    @_translate
    async def get_leverage(
        self,
        session: AdapterSession,
        instrument: Instrument,
    ) -> LeverageSetting:
        """SIMULATED read of the leverage set_leverage stores. Not market data."""
        self._require_session(session)
        await self._immediate(self._plan.take("get_leverage", session.account_ref))
        known = self._known(instrument)
        stored = self._account(session).leverage.get(known.canonical_symbol)
        if stored is None:
            return LeverageSetting(leverage=1, margin_mode=MarginMode.CROSS)
        leverage, margin_mode = stored
        return LeverageSetting(leverage=leverage, margin_mode=margin_mode)

    @_translate
    async def set_leverage(
        self,
        session: AdapterSession,
        instrument: Instrument,
        leverage: int,
        margin_mode: MarginMode,
    ) -> None:
        self._require_session(session)
        fault = self._plan.take("set_leverage", session.account_ref)
        await self._immediate(fault)
        if fault is not None and fault.kind is FaultKind.TIMEOUT_BEFORE_SEND:
            raise self.map_error(_SimulatedTimeout())
        known = self._known(instrument)
        if isinstance(leverage, bool) or not isinstance(leverage, int) or leverage < 1:
            raise ValidationFailed("leverage must be a positive whole number")
        if leverage > known.max_leverage:
            raise ValidationFailed("leverage is above the instrument maximum")
        if margin_mode is not MarginMode.CROSS:
            raise ValidationFailed("simulated venue only supports CROSS margin")
        self._account(session).leverage[known.canonical_symbol] = (leverage, margin_mode)
        if fault is not None and fault.kind is FaultKind.TIMEOUT_AFTER_SEND:
            raise self.map_error(_SimulatedTimeout())

    @_translate
    async def set_tp_sl(
        self,
        session: AdapterSession,
        instrument: Instrument,
        take_profit: Decimal | None,
        stop_loss: Decimal | None,
        tp_client_order_id: str | None = None,
        sl_client_order_id: str | None = None,
    ) -> list[ExchangeOrder]:
        """Record attached SIMULATED triggers. No separate orders are created."""
        self._require_session(session)
        fault = self._plan.take("set_tp_sl", session.account_ref)
        await self._immediate(fault)
        if fault is not None and fault.kind is FaultKind.TIMEOUT_BEFORE_SEND:
            raise self.map_error(_SimulatedTimeout())
        known = self._known(instrument)
        self._account(session).attached[known.canonical_symbol] = (take_profit, stop_loss)
        if fault is not None and fault.kind is FaultKind.TIMEOUT_AFTER_SEND:
            raise self.map_error(_SimulatedTimeout())
        return []

    async def subscribe_private(self, session: AdapterSession):
        self._require_session(session)
        account = self._account(session)
        pending = list(account.events)
        account.events.clear()
        if self._drop_events:
            pending.clear()
            self._drop_events = False
        for event in pending:
            yield event
        if self._gap:
            self._gap = False
            yield ConnectionEvent(
                kind=ConnectionEventKind.RECONNECTED_WITH_GAP,
                message="SIMULATED reconnect gap",
            )

    async def aclose(self) -> None:
        self._closed = True

    async def _submit(
        self,
        session: AdapterSession,
        intent: OrderIntent,
        operation: str,
    ) -> ExchangeOrder:
        self._require_session(session)
        account = self._account(session)
        replay = self._replay(account, intent)
        if replay is not None:
            return replay
        fault = self._plan.take(operation, session.account_ref)
        await self._immediate(fault)
        if fault is not None and fault.kind is FaultKind.TIMEOUT_BEFORE_SEND:
            raise self.map_error(_SimulatedTimeout())
        # A second call can pass the first check, wait on a delay, and resume
        # after the other call has already stored this client order id.
        replay = self._replay(account, intent)
        if replay is not None:
            return replay
        order = self._prepare(account, intent)
        fraction = None
        if fault is not None and fault.kind is FaultKind.PARTIAL_FILL:
            fraction = fault.fill_fraction
        planned = self._execution_plan(order, fraction)
        account.order_seq += 1
        order.exchange_order_id = f"FAKE-{account.order_seq}"
        account.orders[order.client_order_id] = order
        self._execute_new(account, order, planned)
        self._emit_order(account, order)
        self._emit_balance(account, order.instrument.margin_asset)
        if fault is not None and fault.kind is FaultKind.TIMEOUT_AFTER_SEND:
            raise self.map_error(_SimulatedTimeout())
        return self._order_view(order)

    def _prepare(self, account: _Account, intent: OrderIntent) -> _Order:
        if intent.take_profit is not None or intent.stop_loss is not None:
            if self._capabilities.tp_sl_style is not TpSlStyle.ATTACHED_TO_ORDER:
                raise ValidationFailed("take_profit and stop_loss are not attached on this venue")
            account.attached[intent.instrument.canonical_symbol] = (
                intent.take_profit,
                intent.stop_loss,
            )
        instrument = self._known(intent.instrument)
        if not instrument.api_tradable:
            raise ValidationFailed("instrument is not tradable")
        if round_down_to_step(intent.quantity, instrument.lot_size) != intent.quantity:
            raise ValidationFailed("quantity is not a lot multiple")
        leverage = self._choose_leverage(account, instrument, intent.leverage)
        mode = account.leverage.get(instrument.canonical_symbol, (leverage, MarginMode.CROSS))[1]
        if intent.limit_price is not None:
            on_tick = round_price_to_tick(intent.limit_price, instrument.tick_size, "down")
            if on_tick != intent.limit_price:
                raise ValidationFailed("limit_price is not a tick multiple")
        self._assert_reduce_only(account, instrument, intent)
        price = self._reserve_price(intent, instrument)
        opening = self._opening_qty(account, instrument, intent)
        if opening > 0:
            notional = opening * price * instrument.contract_multiplier
            if notional < instrument.min_notional:
                raise ValidationFailed("notional is below the minimum")
            required = notional / Decimal(leverage)
            if required > self._available(account, instrument.margin_asset):
                raise InsufficientMargin("SIMULATED margin is not enough")
        return _Order(
            client_order_id=intent.client_order_id,
            instrument=instrument,
            side=intent.order_side,
            order_type=intent.order_type,
            time_in_force=intent.time_in_force,
            quantity=intent.quantity,
            limit_price=intent.limit_price,
            reduce_only=intent.reduce_only,
            leverage=leverage,
            margin_mode=mode,
            exchange_order_id="",
            created_at=self._now(),
        )

    def _replay(self, account: _Account, intent: OrderIntent) -> ExchangeOrder | None:
        existing = account.orders.get(intent.client_order_id)
        if existing is None:
            return None
        if self._same_order(existing, intent):
            return self._order_view(existing)
        raise ExchangeRejected(
            "duplicate client order id with different parameters",
            "SIMULATED",
            "duplicate client order id with different parameters",
        )

    def _same_order(self, order: _Order, intent: OrderIntent) -> bool:
        return (
            order.instrument.canonical_symbol == intent.instrument.canonical_symbol
            and order.side is intent.order_side
            and order.order_type is intent.order_type
            and order.quantity == intent.quantity
            and order.limit_price == intent.limit_price
            and order.reduce_only is intent.reduce_only
            and order.time_in_force is intent.time_in_force
        )

    def _execution_plan(self, order: _Order, fraction: Decimal | None) -> tuple[str, Decimal]:
        """Choose the fill before any account state changes."""
        if order.order_type is OrderType.MARKET or self._crosses(order):
            if order.time_in_force is TimeInForce.ALO:
                raise ExchangeRejected(
                    "SIMULATED post-only order would cross",
                    "SIMULATED",
                    "post only would cross",
                )
            qty = order.quantity
            if fraction is not None:
                qty = round_down_to_step(order.quantity * fraction, order.instrument.lot_size)
                if qty <= 0:
                    raise ValidationFailed("simulated partial fill is below one lot")
            return ("take", qty)
        if order.time_in_force is TimeInForce.IOC or order.order_type is OrderType.MARKET:
            return ("cancel", Decimal("0"))
        return ("rest", Decimal("0"))

    def _execute_new(self, account: _Account, order: _Order, planned: tuple[str, Decimal]) -> None:
        kind, qty = planned
        if kind == "take":
            price = self._aggressive_price(order)
            self._apply_fill(account, order, qty, price, is_maker=False)
            if order.filled_quantity < order.quantity:
                if order.order_type is OrderType.LIMIT and order.time_in_force is TimeInForce.GTC:
                    order.status = OrderStatus.PARTIALLY_FILLED
                else:
                    order.status = OrderStatus.CANCELLED
            return
        if kind == "cancel":
            order.status = OrderStatus.CANCELLED
            return
        order.status = OrderStatus.OPEN

    def _match_resting(self, account: _Account, symbol: str) -> None:
        for order in list(account.orders.values()):
            if order.instrument.canonical_symbol != symbol or order.status not in _OPEN:
                continue
            if order.order_type is not OrderType.LIMIT or not self._crosses(order):
                continue
            remaining = order.quantity - order.filled_quantity
            if order.reduce_only:
                held = account.positions.get((symbol, self._reduce_side(order.side)))
                if held is None or held.size < remaining:
                    self._cancel_if_open(account, order)
                    continue
            self._apply_fill(account, order, remaining, order.limit_price or Decimal("0"), True)
            self._emit_order(account, order)
            self._emit_balance(account, order.instrument.margin_asset)

    def _fill_remaining(self, account: _Account, order: _Order, is_maker: bool) -> None:
        remaining = order.quantity - order.filled_quantity
        if remaining <= 0:
            return
        price = order.limit_price
        if price is None:
            price = self._aggressive_price(order)
        self._apply_fill(account, order, remaining, price, is_maker)
        self._emit_order(account, order)
        self._emit_balance(account, order.instrument.margin_asset)

    def _apply_fill(
        self,
        account: _Account,
        order: _Order,
        qty: Decimal,
        price: Decimal,
        is_maker: bool,
    ) -> None:
        if qty <= 0:
            return
        instrument = order.instrument
        mult = instrument.contract_multiplier
        rate = self._maker_fee if is_maker else self._taker_fee
        fee = qty * price * mult * rate
        if self._mode is PositionMode.HEDGE or order.reduce_only:
            if order.reduce_only:
                self._reduce(account, order, self._reduce_side(order.side), qty, price, fee)
            else:
                self._increase(account, order, self._target_side(order.side), qty, price, fee)
        else:
            opposite = account.positions.get(
                (instrument.canonical_symbol, self._reduce_side(order.side))
            )
            if opposite is not None and opposite.size > 0:
                close_qty = min(qty, opposite.size)
                close_fee = fee * close_qty / qty
                self._reduce(account, order, opposite.side, close_qty, price, close_fee)
                left = qty - close_qty
                if left > 0:
                    self._increase(
                        account,
                        order,
                        self._target_side(order.side),
                        left,
                        price,
                        fee - close_fee,
                    )
            else:
                self._increase(account, order, self._target_side(order.side), qty, price, fee)
        previous = order.filled_quantity
        if previous == 0:
            order.average_price = price
        else:
            assert order.average_price is not None
            order.average_price = (order.average_price * previous + price * qty) / (previous + qty)
        order.filled_quantity += qty
        if order.filled_quantity == order.quantity:
            order.status = OrderStatus.FILLED
        elif order.filled_quantity > order.quantity:
            raise ValidationFailed("simulated fill exceeded the order")
        self._record_fill(account, order, qty, price, fee, is_maker)

    def _increase(
        self,
        account: _Account,
        order: _Order,
        side: PositionSide,
        qty: Decimal,
        price: Decimal,
        fee: Decimal,
    ) -> None:
        asset = order.instrument.margin_asset
        account.wallet[asset] = account.wallet.get(asset, Decimal("0")) - fee
        key = (order.instrument.canonical_symbol, side)
        pos = account.positions.get(key)
        if pos is None:
            account.positions[key] = _Position(
                instrument=order.instrument,
                side=side,
                size=qty,
                entry=price,
                leverage=order.leverage,
                margin_mode=order.margin_mode,
            )
        else:
            pos.entry = (pos.entry * pos.size + price * qty) / (pos.size + qty)
            pos.size += qty
        self._emit_position(account, account.positions[key])

    def _reduce(
        self,
        account: _Account,
        order: _Order,
        side: PositionSide,
        qty: Decimal,
        price: Decimal,
        fee: Decimal,
    ) -> None:
        key = (order.instrument.canonical_symbol, side)
        pos = account.positions[key]
        mult = order.instrument.contract_multiplier
        if pos.side is PositionSide.LONG:
            realized = (price - pos.entry) * qty * mult
        else:
            realized = (pos.entry - price) * qty * mult
        asset = order.instrument.margin_asset
        account.wallet[asset] = account.wallet.get(asset, Decimal("0")) + realized - fee
        pos.size -= qty
        if pos.size == 0:
            del account.positions[key]
        else:
            self._emit_position(account, pos)

    def _record_fill(
        self,
        account: _Account,
        order: _Order,
        qty: Decimal,
        price: Decimal,
        fee: Decimal,
        is_maker: bool,
    ) -> None:
        account.trade_seq += 1
        when = self._now()
        fill = Fill.model_validate(
            {
                "exchange_trade_id": f"FAKE-t{account.trade_seq}",
                "exchange_order_id": order.exchange_order_id,
                "client_order_id": order.client_order_id,
                "instrument_symbol": order.instrument.canonical_symbol,
                "order_side": order.side,
                "price": price,
                "quantity": qty,
                "fee": fee,
                "fee_asset": order.instrument.margin_asset,
                "is_maker": is_maker,
                "timestamp": when,
            }
        )
        account.fills.append(fill)
        account.events.append(FillEvent(fill=fill, timestamp=when))

    def _assert_reduce_only(
        self,
        account: _Account,
        instrument: Instrument,
        intent: OrderIntent,
    ) -> None:
        if not intent.reduce_only:
            return
        side = self._reduce_side(intent.order_side)
        pos = account.positions.get((instrument.canonical_symbol, side))
        if pos is None or intent.quantity > pos.size:
            raise ValidationFailed(
                "reduce_only order is rejected when it does not reduce the position"
            )

    def _opening_qty(
        self,
        account: _Account,
        instrument: Instrument,
        intent: OrderIntent,
    ) -> Decimal:
        if intent.reduce_only:
            return Decimal("0")
        if self._mode is PositionMode.HEDGE:
            return intent.quantity
        opposite = account.positions.get(
            (instrument.canonical_symbol, self._reduce_side(intent.order_side))
        )
        if opposite is None:
            return intent.quantity
        return max(Decimal("0"), intent.quantity - opposite.size)

    def _reserve_price(self, intent: OrderIntent, instrument: Instrument) -> Decimal:
        if intent.order_type is OrderType.MARKET:
            return self._aggressive_price_for(intent.order_side, instrument.canonical_symbol)
        if intent.limit_price is None:
            raise ValidationFailed("limit_price is required")
        return intent.limit_price

    def _aggressive_price(self, order: _Order) -> Decimal:
        return self._aggressive_price_for(order.side, order.instrument.canonical_symbol)

    def _aggressive_price_for(self, side: OrderSide, symbol: str) -> Decimal:
        quote = self._prices.get(symbol)
        if quote is None:
            raise ValidationFailed("no simulated price for this instrument")
        if side is OrderSide.BUY:
            return quote.ask
        return quote.bid

    def _crosses(self, order: _Order) -> bool:
        if order.limit_price is None:
            return order.order_type is OrderType.MARKET
        quote = self._prices.get(order.instrument.canonical_symbol)
        if quote is None:
            raise ValidationFailed("no simulated price for this instrument")
        if order.side is OrderSide.BUY:
            return order.limit_price >= quote.ask
        return order.limit_price <= quote.bid

    def _cancel_if_open(self, account: _Account, order: _Order) -> None:
        if order.status not in _OPEN:
            return
        order.status = OrderStatus.CANCELLED
        self._emit_order(account, order)

    def _choose_leverage(
        self,
        account: _Account,
        instrument: Instrument,
        requested: int | None,
    ) -> int:
        if requested is not None:
            chosen = requested
        else:
            chosen = account.leverage.get(instrument.canonical_symbol, (1, MarginMode.CROSS))[0]
        if chosen > instrument.max_leverage:
            raise ValidationFailed("leverage is above the instrument maximum")
        return chosen

    def _known(self, instrument: Instrument) -> Instrument:
        self._check_shape(instrument)
        known = self._by_symbol.get(instrument.canonical_symbol)
        if known is None:
            raise ValidationFailed("unknown simulated instrument")
        return known

    def _check_shape(self, instrument: Instrument) -> None:
        if not instrument.canonical_symbol.startswith("FAKE-"):
            raise ValidationFailed("simulated symbol must start with FAKE-")
        if not instrument.venue_symbol.startswith("FAKE-"):
            raise ValidationFailed("simulated symbol must start with FAKE-")
        if instrument.exchange_code != "fake":
            raise ValidationFailed("simulated exchange_code must be fake")

    def _require_session(self, session: AdapterSession) -> None:
        if self._closed:
            raise ExchangeDown("SIMULATED adapter is closed")
        if session.environment is not ExchangeEnvironment.TESTNET:
            raise AuthFailed("SIMULATED venue rejects a LIVE session")
        if session.exchange_code != "fake":
            raise AuthFailed("SIMULATED session is for the wrong venue")

    async def _immediate(self, fault: Fault | None) -> None:
        if fault is None:
            return
        if fault.kind is FaultKind.DELAY:
            await self._sleep(fault.delay_seconds)
            return
        if fault.kind is FaultKind.REJECT:
            raise ExchangeRejected("SIMULATED reject", fault.exchange_code, fault.exchange_text)
        if fault.kind is FaultKind.RATE_LIMITED:
            raise RateLimited("SIMULATED rate limit", retry_after=fault.retry_after)
        if fault.kind is FaultKind.EXCHANGE_DOWN:
            raise ExchangeDown("SIMULATED exchange down")
        if fault.kind is FaultKind.AUTH_FAILED:
            raise AuthFailed("SIMULATED auth failed")
        if fault.kind is FaultKind.TIMEOUT_BEFORE_SEND:
            raise self.map_error(_SimulatedTimeout())

    def _account(self, session: AdapterSession) -> _Account:
        account = self._accounts.get(session.account_ref)
        if account is None:
            account = _Account(
                account_ref=session.account_ref,
                wallet=dict(self._initial_balances),
            )
            self._accounts[session.account_ref] = account
        return account

    def _available(self, account: _Account, asset: str) -> Decimal:
        wallet = account.wallet.get(asset, Decimal("0"))
        return wallet - self._used(account, asset)

    def _used(self, account: _Account, asset: str) -> Decimal:
        used = Decimal("0")
        for pos in account.positions.values():
            if pos.instrument.margin_asset != asset:
                continue
            notion = pos.size * pos.entry * pos.instrument.contract_multiplier
            used += notion / Decimal(pos.leverage)
        for order in account.orders.values():
            if order.reduce_only or order.status not in _OPEN:
                continue
            if order.instrument.margin_asset != asset:
                continue
            price = order.limit_price if order.limit_price is not None else order.average_price
            if price is None:
                continue
            remaining = order.quantity - order.filled_quantity
            notion = remaining * price * order.instrument.contract_multiplier
            used += notion / Decimal(order.leverage)
        return used

    def _upnl(self, account: _Account, asset: str) -> Decimal:
        total = Decimal("0")
        for pos in account.positions.values():
            if pos.instrument.margin_asset != asset:
                continue
            mark = self._mark(pos)
            mult = pos.instrument.contract_multiplier
            if pos.side is PositionSide.LONG:
                total += (mark - pos.entry) * pos.size * mult
            else:
                total += (pos.entry - mark) * pos.size * mult
        return total

    def _mark(self, pos: _Position) -> Decimal:
        quote = self._prices.get(pos.instrument.canonical_symbol)
        if quote is None:
            return pos.entry
        return quote.mid

    def _balances(self, account: _Account) -> list[Balance]:
        assets = set(account.wallet)
        for pos in account.positions.values():
            assets.add(pos.instrument.margin_asset)
        rows: list[Balance] = []
        for asset in sorted(assets):
            wallet = account.wallet.get(asset, Decimal("0"))
            used = self._used(account, asset)
            upnl = self._upnl(account, asset)
            rows.append(
                Balance.model_validate(
                    {
                        "account_ref": account.account_ref,
                        "asset": asset,
                        "equity": wallet + upnl,
                        "available_margin": wallet - used,
                        "used_margin": used,
                    }
                )
            )
        return rows

    def _position_view(self, account: _Account, pos: _Position) -> Position:
        return Position.model_validate(
            {
                "instrument": pos.instrument,
                "side": pos.side,
                "size": pos.size,
                "entry_price": pos.entry,
                "mark_price": self._mark(pos),
                "leverage": pos.leverage,
                "margin_mode": pos.margin_mode,
                "unrealized_pnl": self._one_upnl(pos),
            }
        )

    def _one_upnl(self, pos: _Position) -> Decimal:
        mark = self._mark(pos)
        mult = pos.instrument.contract_multiplier
        if pos.side is PositionSide.LONG:
            return (mark - pos.entry) * pos.size * mult
        return (pos.entry - mark) * pos.size * mult

    def _order_for_venue_id(self, account: _Account, venue_order_id: str) -> _Order | None:
        found = [
            order
            for order in account.orders.values()
            if order.exchange_order_id == venue_order_id and venue_order_id != ""
        ]
        if len(found) > 1:
            raise ValidationFailed("simulated venue order id is not unique")
        if not found:
            return None
        return found[0]

    def _finish_lookup(
        self,
        account: _Account,
        instrument: Instrument,
        fault: Fault | None,
        order: _Order | None,
    ) -> ExchangeOrder | None:
        if order is not None and instrument.canonical_symbol != order.instrument.canonical_symbol:
            raise ValidationFailed("simulated order is for a different instrument")
        if fault is not None and fault.kind is FaultKind.STALE_LOOKUP:
            account.stale_left += fault.stale_lookups
        if order is None:
            return None
        if account.stale_left > 0:
            account.stale_left -= 1
            return None
        return self._order_view(order)

    def _order_view(self, order: _Order) -> ExchangeOrder:
        return ExchangeOrder.model_validate(
            {
                "exchange_order_id": order.exchange_order_id,
                "client_order_id": order.client_order_id,
                "instrument_symbol": order.instrument.canonical_symbol,
                "order_side": order.side,
                "order_type": order.order_type,
                "reduce_only": order.reduce_only,
                "limit_price": order.limit_price,
                "time_in_force": order.time_in_force,
                "created_at": order.created_at,
                "status": order.status,
                "quantity": order.quantity,
                "filled_quantity": order.filled_quantity,
                "average_price": order.average_price,
                "raw_status": f"FAKE:{order.status.value}",
            }
        )

    def _emit_order(self, account: _Account, order: _Order) -> None:
        when = self._now()
        account.events.append(OrderUpdate(order=self._order_view(order), timestamp=when))

    def _emit_position(self, account: _Account, pos: _Position) -> None:
        account.events.append(PositionUpdate(position=self._position_view(account, pos)))

    def _emit_balance(self, account: _Account, asset: str) -> None:
        for row in self._balances(account):
            if row.asset == asset:
                account.events.append(BalanceUpdate(balance=row))

    def _now(self) -> datetime:
        return self._utc(self._clock())

    def _utc(self, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() != timedelta(0):
            raise ValidationFailed("timestamp must be timezone-aware UTC")
        return value.astimezone(UTC)

    def _build_capabilities(self) -> ExchangeCapabilities:
        hedge = self._mode is PositionMode.HEDGE
        return ExchangeCapabilities.model_validate(
            {
                "exchange_code": "fake",
                "supported_order_types": [OrderType.MARKET, OrderType.LIMIT],
                "supported_time_in_force": [TimeInForce.GTC, TimeInForce.IOC, TimeInForce.ALO],
                "supports_reduce_only": True,
                "supports_post_only": True,
                "tp_sl_style": TpSlStyle.ATTACHED_TO_ORDER,
                "position_modes": [PositionMode.HEDGE if hedge else PositionMode.ONE_WAY],
                "margin_modes": [MarginMode.CROSS],
                "supports_leverage_per_side": hedge,
                "supports_client_order_id": True,
                "supports_order_lookup_by_client_id": True,
                "supports_cancel_all": True,
                "supports_set_leverage": True,
                "supports_tp_sl": True,
                "supports_private_stream": True,
                "supports_close_position": True,
                "max_orders_per_batch": 10,
                "has_testnet": True,
                "market_order_style": MarketOrderStyle.NATIVE_MARKET,
                "enforce_price_tick_in_engine": True,
                "credential_style": CredentialStyle.API_KEY_SECRET,
                "withdrawal_permission_detectable": True,
                "requires_kyc_for_trading": False,
                "matrix_reviewed_on": "2020-01-15",
                "notes": "SIMULATED TEST DOUBLE. NOT REAL MARKET DATA.",
            }
        )

    @staticmethod
    def _target_side(side: OrderSide) -> PositionSide:
        if side is OrderSide.BUY:
            return PositionSide.LONG
        return PositionSide.SHORT

    @staticmethod
    def _reduce_side(side: OrderSide) -> PositionSide:
        if side is OrderSide.BUY:
            return PositionSide.SHORT
        return PositionSide.LONG
