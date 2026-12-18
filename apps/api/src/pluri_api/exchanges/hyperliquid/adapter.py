"""Read-only Hyperliquid adapter. It holds no private key and places no orders."""

import asyncio
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Protocol

from pluri_api.domain.enums import (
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
from pluri_api.domain.errors import ExchangeDown, NotSupported, TradingError, ValidationFailed
from pluri_api.domain.models import (
    Balance,
    ExchangeOrder,
    Fill,
    FundingPayment,
    Instrument,
    OrderIntent,
    Position,
)
from pluri_api.exchanges.base import CredentialCheck, ExchangeAdapter
from pluri_api.exchanges.capabilities import ExchangeCapabilities
from pluri_api.exchanges.events import AccountEvent
from pluri_api.exchanges.hyperliquid.account import (
    AccountMode,
    BookSide,
    LeverageType,
    PositionDirection,
    VenueOrder,
    VenueOrderState,
    parse_account_abstraction,
    parse_fills,
    parse_funding,
    parse_open_orders,
    parse_order_status,
    parse_perp_state,
    parse_spot_balances,
    unified_equity_usdc,
)
from pluri_api.exchanges.hyperliquid.info_client import HyperliquidNetwork, info_weight
from pluri_api.exchanges.hyperliquid.instruments import parse_universe
from pluri_api.exchanges.rate_limits import RateLimitConfig, RateLimitPolicy
from pluri_api.exchanges.session import AdapterSession

# VERIFY: docs/EXCHANGE_MATRIX.md does not record these sizes. The numbers are the
# fallback until the official info-endpoint page is checked.
_USER_FILLS_BY_TIME_PAGE_SIZE = 2000
_USER_FILLS_BY_TIME_MAX_ROWS = 10_000
_USER_FUNDING_PAGE_SIZE = 500
# No total is recorded for userFunding, so this adapter applies no total cap there.
_USER_FUNDING_MAX_ROWS: int | None = None
_HISTORY_LIMITS: dict[str, tuple[int, int | None]] = {
    "userFillsByTime": (_USER_FILLS_BY_TIME_PAGE_SIZE, _USER_FILLS_BY_TIME_MAX_ROWS),
    "userFunding": (_USER_FUNDING_PAGE_SIZE, _USER_FUNDING_MAX_ROWS),
}
_MAX_HISTORY_PAGES = 20
_ACCOUNT_MODE_TTL = timedelta(seconds=60)
_ACCOUNT_MODE_MESSAGE = "account mode is not supported yet"
_ORDER_TYPES = {"Limit": OrderType.LIMIT, "Market": OrderType.MARKET}
_TIME_IN_FORCE = {"Gtc": TimeInForce.GTC, "Ioc": TimeInForce.IOC, "Alo": TimeInForce.ALO}
# Recorded website market orders use this tif. It is not GTC, IOC, or ALO.
_UNMAPPED_TIME_IN_FORCE = "FrontendMarket"
_VENUE_STATE = {
    VenueOrderState.OPEN: OrderStatus.OPEN,
    VenueOrderState.PARTIALLY_FILLED: OrderStatus.PARTIALLY_FILLED,
    VenueOrderState.FILLED: OrderStatus.FILLED,
    VenueOrderState.CANCELED: OrderStatus.CANCELLED,
    VenueOrderState.REJECTED: OrderStatus.REJECTED,
    VenueOrderState.OTHER: OrderStatus.UNKNOWN,
}


class InfoClient(Protocol):
    """The read client the adapter calls. Tests pass a fake. The adapter does not close it."""

    async def post_info(self, request_type: str, **params: object) -> object:
        """Send one info request and return the decoded JSON value."""


class HyperliquidAdapter(ExchangeAdapter):
    """Translate Hyperliquid info reads. This adapter cannot trade."""

    def __init__(
        self,
        network: HyperliquidNetwork,
        master_address: str,
        info_client: InfoClient,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if not isinstance(network, HyperliquidNetwork):
            raise ValidationFailed("hyperliquid network is not supported")
        if not isinstance(master_address, str) or not _is_address(master_address):
            raise ValidationFailed("hyperliquid master address is not a wallet address")
        if info_client is None or not hasattr(info_client, "post_info"):
            raise ValidationFailed("hyperliquid info client is required")
        self._network = network
        self._master_address = master_address
        self._info = info_client
        self._closed = False
        self._clock = clock if clock is not None else _utc_now
        # Placement code must bypass this cache.
        self._unified_until: datetime | None = None
        self._by_coin: dict[str, Instrument] = {}
        self._instruments: list[Instrument] = []
        self._capabilities = _capabilities()
        self._rate_limits = _rate_limits()

    @property
    def exchange_code(self) -> str:
        return "hyperliquid"

    @property
    def capabilities(self) -> ExchangeCapabilities:
        return self._capabilities

    @property
    def rate_limits(self) -> RateLimitConfig:
        return self._rate_limits

    async def validate_credentials(self, session: AdapterSession) -> CredentialCheck:
        self._session(session)
        raise NotSupported("validate_credentials")

    async def ping(self, session: AdapterSession) -> None:
        self._session(session)
        await self._post("allMids")

    async def list_instruments(self, session: AdapterSession) -> list[Instrument]:
        self._session(session)
        await self._load_universe()
        return list(self._instruments)

    async def get_balances(self, session: AdapterSession) -> list[Balance]:
        self._session(session)
        await self._require_unified_account()
        spot = self._parse("spotClearinghouseState", parse_spot_balances, await self._post(
            "spotClearinghouseState", user=self._master_address
        ))
        equity = self._parse(
            "spotClearinghouseState",
            lambda balances: unified_equity_usdc(balances, AccountMode.UNIFIED),
            spot,
        )
        perp = self._parse(
            "clearinghouseState",
            parse_perp_state,
            await self._post("clearinghouseState", user=self._master_address),
        )
        # perps_account_value is only the perps view. Equity is the USDC total above.
        return [
            self._model(
                "clearinghouseState",
                Balance,
                {
                    "account_ref": session.account_ref,
                    "asset": "USDC",
                    "equity": equity,
                    "available_margin": None,
                    "used_margin": perp.margin_summary.total_margin_used,
                },
            )
        ]

    async def get_positions(self, session: AdapterSession) -> list[Position]:
        self._session(session)
        await self._require_unified_account()
        perp = self._parse(
            "clearinghouseState",
            parse_perp_state,
            await self._post("clearinghouseState", user=self._master_address),
        )
        instruments = await self._coins([item.coin for item in perp.positions])
        positions: list[Position] = []
        for item in perp.positions:
            instrument = instruments[item.coin]
            # Derived. The clearinghouse position has position value and size, not a mark price.
            mark = item.position_value / item.size
            if item.side is PositionDirection.LONG:
                side = PositionSide.LONG
            else:
                side = PositionSide.SHORT
            if item.leverage_mode is LeverageType.CROSS:
                mode = MarginMode.CROSS
            else:
                mode = MarginMode.ISOLATED
            positions.append(
                self._model(
                    "clearinghouseState",
                    Position,
                    {
                        "instrument": instrument,
                        "side": side,
                        "size": item.size,
                        "entry_price": item.entry_price,
                        "mark_price": mark,
                        "leverage": item.leverage_value,
                        "margin_mode": mode,
                        "liquidation_price": item.liquidation_price,
                        "unrealized_pnl": item.unrealized_pnl,
                    },
                )
            )
        return positions

    async def get_open_orders(self, session: AdapterSession) -> list[ExchangeOrder]:
        self._session(session)
        await self._require_unified_account()
        orders = self._parse(
            "frontendOpenOrders",
            parse_open_orders,
            await self._post("frontendOpenOrders", user=self._master_address),
        )
        flat = _flatten(orders)
        instruments = await self._coins([item.coin for item in flat])
        return [
            self._order("frontendOpenOrders", item, instruments[item.coin], status=None, raw=None)
            for item in flat
        ]

    async def get_order_by_client_id(
        self,
        session: AdapterSession,
        instrument: Instrument,
        client_order_id: str,
    ) -> ExchangeOrder | None:
        self._session(session)
        raise NotSupported("get_order_by_client_id")

    async def get_order_by_venue_id(
        self,
        session: AdapterSession,
        instrument: Instrument,
        venue_order_id: str,
    ) -> ExchangeOrder | None:
        self._session(session)
        oid = _oid_param(venue_order_id)
        await self._require_unified_account()
        parsed = self._parse(
            "orderStatus",
            parse_order_status,
            await self._post(
                "orderStatus",
                user=self._master_address,
                oid=oid,
            ),
        )
        if parsed.state is VenueOrderState.UNKNOWN_OID:
            return None
        order = parsed.order
        if order is None or parsed.raw_status is None:
            raise ValidationFailed("hyperliquid orderStatus response could not be read")
        instruments = await self._coins([order.coin])
        found = instruments[order.coin]
        if found.canonical_symbol != instrument.canonical_symbol:
            raise ValidationFailed("hyperliquid order is for a different instrument")
        status = _VENUE_STATE.get(parsed.state)
        if status is None:
            raise ValidationFailed("hyperliquid orderStatus response could not be read")
        return self._order(
            "orderStatus",
            order,
            found,
            status=status,
            raw=parsed.raw_status,
            filled=parsed.filled_size,
        )

    async def get_fills(self, session: AdapterSession, since: datetime) -> list[Fill]:
        self._session(session)
        await self._require_unified_account()
        rows = await self._history("userFillsByTime", since, parse_fills, lambda row: str(row.tid))
        rows.sort(key=lambda item: (item.time, item.tid))
        instruments = await self._coins([item.coin for item in rows])
        fills: list[Fill] = []
        for item in rows:
            side = OrderSide.BUY if item.side is BookSide.BUY else OrderSide.SELL
            fills.append(
                self._model(
                    "userFillsByTime",
                    Fill,
                    {
                        "exchange_trade_id": str(item.tid),
                        "exchange_order_id": str(item.oid),
                        "client_order_id": None,
                        "instrument_symbol": instruments[item.coin].canonical_symbol,
                        "order_side": side,
                        "price": item.px,
                        "quantity": item.sz,
                        "fee": item.fee,
                        "fee_asset": item.fee_token,
                        "is_maker": not item.is_taker,
                        "timestamp": item.time,
                    },
                )
            )
        return fills

    async def get_funding_payments(
        self,
        session: AdapterSession,
        since: datetime,
    ) -> list[FundingPayment]:
        self._session(session)
        await self._require_unified_account()
        rows = await self._history(
            "userFunding",
            since,
            parse_funding,
            lambda row: f"{row.hash}:{row.time.isoformat()}:{row.coin}",
        )
        rows.sort(key=lambda item: item.time)
        instruments = await self._coins([item.coin for item in rows])
        return [
            self._model(
                "userFunding",
                FundingPayment,
                {
                    "instrument_symbol": instruments[item.coin].canonical_symbol,
                    "timestamp": item.time,
                    "amount": item.amount_received,
                    "rate": item.funding_rate,
                },
            )
            for item in rows
        ]

    async def place_order(self, session: AdapterSession, intent: OrderIntent) -> ExchangeOrder:
        self._session(session)
        raise NotSupported("place_order")

    async def cancel_order(
        self,
        session: AdapterSession,
        instrument: Instrument,
        client_order_id: str,
    ) -> ExchangeOrder:
        self._session(session)
        raise NotSupported("cancel_order")

    async def cancel_all(
        self,
        session: AdapterSession,
        instrument: Instrument | None,
    ) -> list[ExchangeOrder]:
        self._session(session)
        raise NotSupported("cancel_all")

    async def close_position(
        self,
        session: AdapterSession,
        instrument: Instrument,
        quantity: Decimal | None,
        client_order_id: str,
        position_side: PositionSide | None = None,
    ) -> ExchangeOrder:
        self._session(session)
        raise NotSupported("close_position")

    async def set_leverage(
        self,
        session: AdapterSession,
        instrument: Instrument,
        leverage: int,
        margin_mode: MarginMode,
    ) -> None:
        self._session(session)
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
        self._session(session)
        raise NotSupported("set_tp_sl")

    async def subscribe_private(self, session: AdapterSession) -> AsyncIterator[AccountEvent]:
        self._session(session)
        raise NotSupported("subscribe_private")
        yield  # pragma: no cover

    async def aclose(self) -> None:
        self._closed = True

    def map_error(self, exc: Exception) -> TradingError:
        if isinstance(exc, asyncio.CancelledError):
            raise exc
        if isinstance(exc, TradingError):
            return exc
        return ExchangeDown("hyperliquid is unavailable")

    def _session(self, session: AdapterSession) -> None:
        if self._closed:
            raise ValidationFailed("hyperliquid adapter is closed")
        if session.exchange_code != self.exchange_code:
            raise ValidationFailed("session is for a different exchange")
        expected = (
            ExchangeEnvironment.TESTNET
            if self._network is HyperliquidNetwork.TESTNET
            else ExchangeEnvironment.LIVE
        )
        if session.environment is not expected:
            raise ValidationFailed("session network does not match the adapter")

    async def _require_unified_account(self) -> None:
        # Placement code must bypass this cache.
        now = self._clock()
        if self._unified_until is not None and now < self._unified_until:
            return
        raw = await self._post("userAbstraction", user=self._master_address)
        try:
            mode = parse_account_abstraction(raw)
        except ValidationFailed as exc:
            if exc.message == _ACCOUNT_MODE_MESSAGE:
                raise
            raise ValidationFailed(
                "hyperliquid userAbstraction response could not be read"
            ) from None
        except ValueError:
            raise ValidationFailed(
                "hyperliquid userAbstraction response could not be read"
            ) from None
        if mode is not AccountMode.UNIFIED:
            self._unified_until = None
            raise ValidationFailed(_ACCOUNT_MODE_MESSAGE)
        self._unified_until = now + _ACCOUNT_MODE_TTL

    async def _load_universe(self) -> None:
        raw = await self._post("meta")
        rows = self._parse("meta", parse_universe, raw)
        self._instruments = [item.instrument for item in rows]
        self._by_coin = {item.instrument.venue_symbol: item.instrument for item in rows}

    async def _coins(self, coins: list[str]) -> dict[str, Instrument]:
        if not self._by_coin:
            await self._load_universe()
        if any(coin not in self._by_coin for coin in coins):
            await self._load_universe()
        found: dict[str, Instrument] = {}
        for coin in coins:
            instrument = self._by_coin.get(coin)
            if instrument is None:
                raise ValidationFailed(
                    f"hyperliquid coin is not in the universe: {_coin_label(coin)}"
                )
            found[coin] = instrument
        return found

    async def _history(self, request_type: str, since: datetime, parser, identity):
        page_size, max_rows = _HISTORY_LIMITS[request_type]
        start_ms = _millis(since)
        seen: set[str] = set()
        kept: list = []
        for _page in range(_MAX_HISTORY_PAGES):
            try:
                raw = await self._info.post_info(
                    request_type,
                    user=self._master_address,
                    startTime=start_ms,
                )
            except asyncio.CancelledError:
                raise
            except TradingError:
                raise
            except Exception:
                raise ExchangeDown(
                    f"hyperliquid {request_type} history is incomplete"
                ) from None
            rows = self._parse(request_type, parser, raw)
            raw_count = len(raw) if isinstance(raw, list) else len(rows)
            added = []
            newest: datetime | None = None
            for row in rows:
                when = row.time
                if newest is None or when > newest:
                    newest = when
                key = identity(row)
                if key not in seen:
                    seen.add(key)
                    added.append(row)
            if raw_count >= page_size and not added:
                raise ExchangeDown(f"hyperliquid {request_type} history is incomplete")
            kept.extend(added)
            if max_rows is not None and len(kept) >= max_rows:
                raise ExchangeDown(
                    f"hyperliquid {request_type} history exceeds what the venue serves "
                    "for the requested range"
                )
            if raw_count < page_size:
                return kept
            if newest is None:
                raise ExchangeDown(f"hyperliquid {request_type} history is incomplete")
            start_ms = _millis(newest)
        raise ExchangeDown(f"hyperliquid {request_type} history is incomplete")

    async def _post(self, request_type: str, **params: object) -> object:
        try:
            return await self._info.post_info(request_type, **params)
        except asyncio.CancelledError:
            raise
        except TradingError:
            raise
        except Exception:
            raise ExchangeDown("hyperliquid is unavailable") from None

    def _parse(self, request_type: str, parser, raw):
        try:
            return parser(raw)
        except ValidationFailed as exc:
            if exc.message == _ACCOUNT_MODE_MESSAGE:
                raise
            raise ValidationFailed(
                f"hyperliquid {request_type} response could not be read"
            ) from None
        except ValueError:
            raise ValidationFailed(
                f"hyperliquid {request_type} response could not be read"
            ) from None

    def _model(self, request_type: str, model, payload):
        try:
            return model.model_validate(payload)
        except ValueError:
            raise ValidationFailed(
                f"hyperliquid {request_type} response could not be read"
            ) from None

    def _order(
        self,
        request_type: str,
        order: VenueOrder,
        instrument: Instrument,
        *,
        status: OrderStatus | None,
        raw: str | None,
        filled: Decimal | None = None,
    ) -> ExchangeOrder:
        order_type = _ORDER_TYPES.get(order.order_type)
        if order_type is None:
            raise ValidationFailed(f"hyperliquid {request_type} response could not be read")
        if order.tif == _UNMAPPED_TIME_IN_FORCE:
            time_in_force = None
        else:
            time_in_force = _TIME_IN_FORCE.get(order.tif)
            if time_in_force is None:
                raise ValidationFailed(f"hyperliquid {request_type} response could not be read")
        filled_quantity = order.original_size - order.remaining_size if filled is None else filled
        if status is None:
            status = OrderStatus.PARTIALLY_FILLED if filled_quantity > 0 else OrderStatus.OPEN
            raw = "open"
        side = OrderSide.BUY if order.side is BookSide.BUY else OrderSide.SELL
        return self._model(
            request_type,
            ExchangeOrder,
            {
                "exchange_order_id": str(order.oid),
                "client_order_id": None,
                "instrument_symbol": instrument.canonical_symbol,
                "order_side": side,
                "order_type": order_type,
                "reduce_only": order.reduce_only,
                "limit_price": order.limit_price,
                "time_in_force": time_in_force,
                "created_at": order.timestamp,
                "status": status,
                "quantity": order.original_size,
                "filled_quantity": filled_quantity,
                "average_price": None,
                "raw_status": raw,
            },
        )


def _flatten(orders: list[VenueOrder]) -> list[VenueOrder]:
    flat: list[VenueOrder] = []
    for order in orders:
        flat.append(order)
        flat.extend(_flatten(list(order.children)))
    return flat


def _oid_param(venue_order_id: str) -> int:
    if not isinstance(venue_order_id, str) or not venue_order_id.isdigit():
        raise ValidationFailed("hyperliquid order id is not a venue order id")
    return int(venue_order_id)


def _millis(value: datetime) -> int:
    if value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise ValidationFailed("timestamp must be timezone-aware UTC")
    elapsed = value - datetime(1970, 1, 1, tzinfo=UTC)
    return elapsed // timedelta(milliseconds=1)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _coin_label(coin: str) -> str:
    if 1 <= len(coin) <= 32 and coin.isascii() and coin.isalnum():
        return coin
    return "unrecognized"


def _is_address(value: str) -> bool:
    if len(value) != 42 or not value.startswith("0x"):
        return False
    return all(character in "0123456789abcdefABCDEF" for character in value[2:])


def _capabilities() -> ExchangeCapabilities:
    return ExchangeCapabilities.model_validate(
        {
            "exchange_code": "hyperliquid",
            "supported_order_types": [OrderType.LIMIT, OrderType.MARKET],
            "supported_time_in_force": [TimeInForce.GTC, TimeInForce.IOC, TimeInForce.ALO],
            "supports_reduce_only": True,
            "supports_post_only": True,
            "tp_sl_style": TpSlStyle.SEPARATE_TRIGGER_ORDERS,
            "position_modes": [PositionMode.ONE_WAY],
            "margin_modes": [MarginMode.CROSS, MarginMode.ISOLATED],
            "supports_leverage_per_side": False,
            "supports_client_order_id": False,
            "supports_order_lookup_by_client_id": False,
            "supports_cancel_all": False,
            "supports_set_leverage": False,
            "supports_tp_sl": False,
            "supports_private_stream": False,
            "supports_close_position": False,
            "max_orders_per_batch": 1,
            "has_testnet": True,
            "market_order_style": MarketOrderStyle.IOC_LIMIT_WITH_SLIPPAGE,
            "enforce_price_tick_in_engine": False,
            "credential_style": CredentialStyle.AGENT_WALLET,
            "withdrawal_permission_detectable": False,
            "requires_kyc_for_trading": False,
            "read_only": True,
            "max_open_orders_per_account": None,
            "matrix_reviewed_on": "2026-12-17",
            "notes": (
                "Read-only. Client-id mapping is not defined yet. Market style is VERIFY. "
                "One-way mode is not a matrix row. Open-order cap grows from 1000 to 5000. "
                "Batch maximum is not in the matrix. Price rule is significant figures."
            ),
        }
    )


def _rate_limits() -> RateLimitConfig:
    """Declared budget from the matrix. The live bucket stays in the info client."""
    weights = {
        "ping": info_weight("allMids"),
        "list_instruments": info_weight("meta"),
        "get_balances": info_weight("userAbstraction")
        + info_weight("spotClearinghouseState")
        + info_weight("clearinghouseState"),
        "get_positions": info_weight("userAbstraction") + info_weight("clearinghouseState"),
        "get_open_orders": info_weight("userAbstraction") + info_weight("frontendOpenOrders"),
        "get_order_by_venue_id": info_weight("userAbstraction") + info_weight("orderStatus"),
        "get_fills": info_weight("userAbstraction") + info_weight("userFillsByTime"),
        "get_funding_payments": info_weight("userAbstraction") + info_weight("userFunding"),
    }
    return RateLimitConfig(
        policies=[
            RateLimitPolicy(
                name="rest",
                window_seconds=60,
                max_weight=1200,
                scope=RateLimitScope.IP,
            )
        ],
        default_request_weights=weights,
    )
