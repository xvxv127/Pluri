"""Hyperliquid adapter. Read-only unless trading dependencies are supplied.

The agent private key is never stored on the adapter. It arrives per call in
session.secrets as a SecretStr under hl_testnet_agent_private_key.
When intent.leverage is set, place_order checks the venue leverage and refuses
if it differs; the engine calls set_leverage first. set_leverage is cross only.
A restart loses the in-process ledger, so the engine must look up the latest
attempt before creating a new client id.

A GTC or ALO filled reply whose total size is below the intent quantity is
reported as UNKNOWN with raw_status filled_partial. An IOC remainder never
rests, so a partial IOC fill is CANCELLED with raw_status filled_partial.
The reply shape for a partial immediate fill is not recorded: VERIFY. The
engine must reconcile by lookup and fills. A market order is sent as an IOC
limit at the preflight mid plus or minus max_slippage_bps. The place_order
result keeps order_type MARKET and limit_price None. A later lookup shows
the venue LIMIT/Ioc order.
"""

import asyncio
import math
import re
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Protocol

from eth_account import Account
from pydantic import SecretStr

from pluri_api.domain.enums import (
    CancelOutcome,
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
    NotSupported,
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
from pluri_api.domain.money import parse_decimal
from pluri_api.exchanges.base import CredentialCheck, ExchangeAdapter
from pluri_api.exchanges.capabilities import ExchangeCapabilities
from pluri_api.exchanges.events import AccountEvent
from pluri_api.exchanges.hyperliquid.account import (
    AccountMode,
    ActiveAssetLeverage,
    BookSide,
    ExtraAgent,
    LeverageType,
    PositionDirection,
    VenueOrder,
    VenueOrderState,
    agent_seconds_left,
    parse_account_abstraction,
    parse_active_asset_data,
    parse_extra_agents,
    parse_fills,
    parse_funding,
    parse_open_orders,
    parse_order_status,
    parse_perp_state,
    parse_spot_balances,
    unified_equity_usdc,
)
from pluri_api.exchanges.hyperliquid.exchange_responses import (
    Error,
    Filled,
    Resting,
    Success,
    Waiting,
    parse_cancel_response,
    parse_order_response,
    parse_update_leverage_response,
    safe_exchange_text,
)
from pluri_api.exchanges.hyperliquid.info_client import HyperliquidNetwork, info_weight
from pluri_api.exchanges.hyperliquid.instruments import (
    HyperliquidPerpetual,
    is_valid_price,
    is_valid_size,
    parse_universe,
    slippage_limit_price,
)
from pluri_api.exchanges.hyperliquid.ledger import (
    Fingerprint,
    LedgerEntry,
    LedgerState,
    PlacementLedger,
)
from pluri_api.exchanges.hyperliquid.signing import (
    cancel_by_cloid_action,
    cancel_by_oid_action,
    order_action,
    order_wire,
    sign_l1_action,
    update_leverage_action,
)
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
# Existing scripts and tests already use this settings name for the agent key.
AGENT_SECRET_NAME = "hl_testnet_agent_private_key"
_CLIENT_ID = re.compile(r"^[0-9a-f]{32}$")
_VENUE_CLOID = re.compile(r"^0x[0-9a-f]{32}$")
_EXPIRES_AFTER_MS = 8000
_CONCLUSIVE_AFTER_MS = 10_000
_WIRE_TIF = {TimeInForce.GTC: "Gtc", TimeInForce.IOC: "Ioc", TimeInForce.ALO: "Alo"}
_UNKNOWN = "hyperliquid exchange outcome is unknown"
_MARGIN = "hyperliquid margin is not enough"
_AUTH = "hyperliquid signing wallet is not an approved agent"
_OX_HEX = re.compile(r"(?i)0x[0-9a-f]+")
_ID_USED = "client order id was already used"
_ID_ABSENT = "client order id was already used and the order was never found"
# Cold-cache placement without leverage: meta 20 + userAbstraction 20 + allMids 2
# + action 1 = 43. LIMIT skips allMids; MARKET uses it.
# When intent.leverage is set, place_order also reads activeAssetData (weight 20).
# The declared weight is the MARKET worst case with that extra read: 63.
_PLACE_ORDER_WEIGHT_WITHOUT_LEVERAGE = (
    1 + info_weight("meta") + info_weight("userAbstraction") + info_weight("allMids")
)
_PLACE_ORDER_WEIGHT = _PLACE_ORDER_WEIGHT_WITHOUT_LEVERAGE + info_weight("activeAssetData")
_LEVERAGE_DIFFERS = (
    "hyperliquid venue leverage differs; call set_leverage first"
)
# Cold-cache cancel: meta 20 + action 1 + lookup userAbstraction 20 + orderStatus 2.
_CANCEL_ORDER_WEIGHT = (
    1 + info_weight("meta") + info_weight("userAbstraction") + info_weight("orderStatus")
)
_VALIDATE_WEIGHT = info_weight("userAbstraction") + info_weight("extraAgents")
# Cold-cache set_leverage: meta 20 + action 1 + activeAssetData 20.
_SET_LEVERAGE_WEIGHT = info_weight("meta") + 1 + info_weight("activeAssetData")
# get_leverage is the same activeAssetData read. Weight 20 is assumed. VERIFY.
_GET_LEVERAGE_WEIGHT = info_weight("activeAssetData")
# close_position reads positions, then places one reduce-only MARKET order.
# Declared weight is the positions read plus the place_order worst case. VERIFY.
_GET_POSITIONS_WEIGHT = info_weight("userAbstraction") + info_weight("clearinghouseState")
_CLOSE_POSITION_WEIGHT = _PLACE_ORDER_WEIGHT + _GET_POSITIONS_WEIGHT
# Conservative batch size. VERIFY the real venue limit.
_CANCEL_ALL_BATCH = 50
# Official open-order cap is 5,000. VERIFY that cancel_all never sees more.
_CANCEL_ALL_MAX_ORDERS = 5000
_CANCEL_ALL_NOT_SENT = "hyperliquid cancel batch was not sent"
# One chosen open order: the read result, the perp asset index, and the Instrument
# resolved before any send.
_CancelTarget = tuple[ExchangeOrder, int, Instrument]


@dataclass
class _CancelBatchState:
    """Per-batch flags for one cancel_all call. Never stored on the adapter."""

    attempted: bool = False
    expires_after: int = 0


@dataclass
class _CancelCallState:
    """Per-call flags for one cancel_all. Never stored on the adapter."""

    dropped: bool = False
    skipped_unsupported_orders: int = 0


def _cancel_batch_weight(batch_length: int) -> int:
    """Exchange action weight: 1 plus floor(batch length / 40). Official docs."""
    return 1 + batch_length // 40


def _cancel_all_weight() -> int:
    """Cold-cache cancel_all: open-orders read, meta, then one action per batch.

    Open-orders read is userAbstraction 20 plus frontendOpenOrders 20. Meta is 20.
    Each batch weighs 1 plus floor(batch length / 40). Worst case is 5,000 orders
    in batches of 50. VERIFY the batch size and the open-order cap in live use.
    """
    remaining = _CANCEL_ALL_MAX_ORDERS
    actions = 0
    while remaining > 0:
        size = remaining if remaining < _CANCEL_ALL_BATCH else _CANCEL_ALL_BATCH
        actions += _cancel_batch_weight(size)
        remaining -= size
    return (
        info_weight("userAbstraction")
        + info_weight("frontendOpenOrders")
        + info_weight("meta")
        + actions
    )


_CANCEL_ALL_WEIGHT = _cancel_all_weight()
_TERMINAL = frozenset(
    {OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.REJECTED, OrderStatus.EXPIRED}
)
_OPENISH = frozenset({OrderStatus.OPEN, OrderStatus.PARTIALLY_FILLED})
_AGENT_MISSING = "hyperliquid agent key is not approved"
_AGENT_EXPIRED = "hyperliquid agent key is expired"
_AGENT_BAD = "hyperliquid agent key is invalid"
_AGENT_OK = "hyperliquid agent key is approved"
_EXTRA_AGENTS_UNREADABLE = "hyperliquid extraAgents response could not be read"
_DAY_SECONDS = 86_400
_WARN_DAYS = 14
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class AgentApprovalOutcome(StrEnum):
    APPROVED = "APPROVED"
    NOT_LISTED = "NOT_LISTED"
    EXPIRED = "EXPIRED"
    NO_EXPIRY_INFO = "NO_EXPIRY_INFO"
    ACCOUNT_MODE_UNSUPPORTED = "ACCOUNT_MODE_UNSUPPORTED"
    KEY_UNUSABLE = "KEY_UNUSABLE"


@dataclass(frozen=True)
class AgentApproval:
    """Agent approval check. Repr never shows an address, key, or reply."""

    outcome: AgentApprovalOutcome
    valid_until_ms: int | None = None

    def __repr__(self) -> str:
        return "AgentApproval()"

    def __str__(self) -> str:
        return "AgentApproval()"


class InfoClient(Protocol):
    """The read client the adapter calls. Tests pass a fake. The adapter does not close it."""

    async def post_info(self, request_type: str, **params: object) -> object:
        """Send one info request and return the decoded JSON value."""


class ExchangeClient(Protocol):
    """The signed-action client. Tests pass a fake. The adapter does not close it."""

    async def post_action(
        self,
        action: object,
        nonce: int,
        signature: object,
        expires_after: int | None = None,
    ) -> dict[str, object]:
        """Send one action. Never retried by the adapter."""


class NonceSource(Protocol):
    """Per-signer nonce source. Tests pass a fake or the real manager."""

    def next(self, signer: str) -> int:
        """Return the next unused nonce for this signer."""


class SkewGuard(Protocol):
    """Clock check required before a signed action is sent."""

    async def ensure_within_limit(self) -> None:
        """Raise when the local clock cannot be shown to match the exchange."""


class HyperliquidAdapter(ExchangeAdapter):
    """Translate Hyperliquid reads, and limit-order placement when trading deps exist.

    One adapter instance per account; the engine must build one per account.
    """

    def __init__(
        self,
        network: HyperliquidNetwork,
        master_address: str,
        info_client: InfoClient,
        clock: Callable[[], datetime] | None = None,
        *,
        exchange_client: ExchangeClient | None = None,
        nonce_manager: NonceSource | None = None,
        skew_guard: SkewGuard | None = None,
        ms_clock: Callable[[], int] | None = None,
    ) -> None:
        if not isinstance(network, HyperliquidNetwork):
            raise ValidationFailed("hyperliquid network is not supported")
        if not isinstance(master_address, str) or not _is_address(master_address):
            raise ValidationFailed("hyperliquid master address is not a wallet address")
        if info_client is None or not hasattr(info_client, "post_info"):
            raise ValidationFailed("hyperliquid info client is required")
        trading = (exchange_client, nonce_manager, skew_guard)
        present = tuple(item is not None for item in trading)
        if any(present) and not all(present):
            raise ValidationFailed("hyperliquid trading dependencies must be supplied together")
        if all(present) and network is not HyperliquidNetwork.TESTNET:
            raise ValidationFailed("hyperliquid placement is testnet only")
        if exchange_client is not None and not hasattr(exchange_client, "post_action"):
            raise ValidationFailed("hyperliquid exchange client is required")
        if nonce_manager is not None and not hasattr(nonce_manager, "next"):
            raise ValidationFailed("hyperliquid nonce manager is required")
        if skew_guard is not None and not hasattr(skew_guard, "ensure_within_limit"):
            raise ValidationFailed("hyperliquid clock skew guard is required")
        self._network = network
        self._master_address = master_address
        self._info = info_client
        self._closed = False
        self._clock = clock if clock is not None else _utc_now
        self._ms_clock = ms_clock if ms_clock is not None else _now_ms
        self._exchange = exchange_client
        self._nonces = nonce_manager
        self._skew = skew_guard
        self._trading = all(present)
        self._unified_until: datetime | None = None
        self._by_coin: dict[str, Instrument] = {}
        self._by_perp: dict[str, HyperliquidPerpetual] = {}
        self._instruments: list[Instrument] = []
        self._capabilities = _trading_capabilities() if self._trading else _capabilities()
        self._rate_limits = _rate_limits(trading=self._trading)
        self._ledger = PlacementLedger()
        self._ledger_lock = asyncio.Lock()
        self._cancel_all_lock = asyncio.Lock()
        self._inflight: dict[tuple[str, str], asyncio.Task[ExchangeOrder]] = {}
        self._cancel_tasks: set[asyncio.Task[ExchangeOrder]] = set()
        self._cancel_all_tasks: set[asyncio.Task[CancelAllResult]] = set()
        self._leverage_tasks: set[asyncio.Task[None]] = set()
        self._account_ref: str | None = None

    @property
    def exchange_code(self) -> str:
        return "hyperliquid"

    @property
    def capabilities(self) -> ExchangeCapabilities:
        return self._capabilities

    @property
    def rate_limits(self) -> RateLimitConfig:
        return self._rate_limits

    async def check_agent_approval(self, session: AdapterSession) -> AgentApproval:
        """Return the agent approval outcome. Messages never include secrets."""
        self._session(session)
        if not self._trading:
            raise NotSupported("validate_credentials")
        secret = session.secrets.get(AGENT_SECRET_NAME)
        if not isinstance(secret, SecretStr):
            return AgentApproval(AgentApprovalOutcome.KEY_UNUSABLE)
        try:
            agent_address = _agent_address(secret)
        except ValidationFailed:
            return AgentApproval(AgentApprovalOutcome.KEY_UNUSABLE)
        try:
            await self._require_unified_account()
        except ValidationFailed as exc:
            if exc.message == _ACCOUNT_MODE_MESSAGE:
                return AgentApproval(AgentApprovalOutcome.ACCOUNT_MODE_UNSUPPORTED)
            raise
        raw = await self._post("extraAgents", user=self._master_address)
        try:
            agents = parse_extra_agents(raw)
        except (ValidationFailed, ValueError):
            if _agent_missing_valid_until(raw, agent_address):
                return AgentApproval(AgentApprovalOutcome.NO_EXPIRY_INFO)
            raise ValidationFailed(_EXTRA_AGENTS_UNREADABLE) from None
        match = next(
            (item for item in agents if item.address.lower() == agent_address.lower()),
            None,
        )
        if match is None:
            return AgentApproval(AgentApprovalOutcome.NOT_LISTED)
        seconds = agent_seconds_left(match, self._clock())
        if seconds <= 0:
            return AgentApproval(AgentApprovalOutcome.EXPIRED)
        return AgentApproval(
            AgentApprovalOutcome.APPROVED,
            _valid_until_ms(match),
        )

    async def validate_credentials(self, session: AdapterSession) -> CredentialCheck:
        """Check that the session agent is approved and unexpired.

        An agent key cannot withdraw, so withdrawal_permission_detected is None.
        Messages never include the agent address, the key, or a raw reply.
        """
        approval = await self.check_agent_approval(session)
        if approval.outcome is AgentApprovalOutcome.KEY_UNUSABLE:
            return self._credential_result(False, _AGENT_BAD)
        if approval.outcome is AgentApprovalOutcome.ACCOUNT_MODE_UNSUPPORTED:
            return self._credential_result(False, _ACCOUNT_MODE_MESSAGE)
        if approval.outcome is AgentApprovalOutcome.NO_EXPIRY_INFO:
            raise ValidationFailed(_EXTRA_AGENTS_UNREADABLE)
        if approval.outcome is AgentApprovalOutcome.NOT_LISTED:
            return self._credential_result(False, _AGENT_MISSING)
        if approval.outcome is AgentApprovalOutcome.EXPIRED:
            return self._credential_result(False, _AGENT_EXPIRED)
        if approval.valid_until_ms is None:
            raise ValidationFailed(_EXTRA_AGENTS_UNREADABLE)
        until = _EPOCH + timedelta(milliseconds=approval.valid_until_ms)
        seconds = math.floor((until - self._clock()).total_seconds())
        days = seconds // _DAY_SECONDS
        if days < _WARN_DAYS:
            return self._credential_result(
                True,
                f"hyperliquid agent key expires in {days} days; renew it",
            )
        return self._credential_result(True, _AGENT_OK)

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
        flat = await self._frontend_open_order_rows()
        instruments = await self._coins([item.coin for item in flat])
        return [self._open_order_row(item, instruments[item.coin]) for item in flat]

    async def get_order_by_client_id(
        self,
        session: AdapterSession,
        instrument: Instrument,
        client_order_id: str,
    ) -> ExchangeOrder | None:
        """Look up one order by client id. None is never proof that the order was not placed."""
        self._session(session)
        if not self._trading:
            raise NotSupported("get_order_by_client_id")
        cloid = _cloid_of(client_order_id)
        await self._require_unified_account()
        parsed = self._parse(
            "orderStatus",
            parse_order_status,
            await self._post(
                "orderStatus",
                user=self._master_address,
                oid=cloid,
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
        mapped = self._order(
            "orderStatus",
            order,
            found,
            status=status,
            raw=parsed.raw_status,
            filled=parsed.filled_size,
        )
        return mapped.model_copy(update={"client_order_id": client_order_id})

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
                        "client_order_id": _client_id_from_cloid(item.cloid),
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
        """Place one LIMIT or MARKET order. Never retries.

        When intent.leverage is set, a new client id first checks activeAssetData.
        The engine calls set_leverage first. A restart loses the in-process ledger,
        so the engine must look up the latest attempt before creating a new id.
        Repeat calls for an existing id are answered from the ledger before any
        info request. A MARKET order is an IOC limit at the preflight mid plus or
        minus max_slippage_bps. The returned order keeps order_type MARKET and
        limit_price None. A later lookup shows the venue LIMIT/Ioc order.
        A GTC or ALO partial fill is UNKNOWN with raw_status filled_partial.
        An IOC partial fill is CANCELLED with raw_status filled_partial: VERIFY.
        """
        self._session(session)
        if not self._trading:
            raise NotSupported("place_order")
        if session.environment is ExchangeEnvironment.LIVE:
            raise ValidationFailed("hyperliquid placement is testnet only")
        fingerprint = self._validate_intent(intent)
        secret = _agent_secret(session)
        answered = await self._answer_from_ledger(session, intent, fingerprint, reserve=False)
        if answered is not None:
            return answered
        perpetual, price = await self._placement_preflight(intent)
        await self._require_matching_leverage(intent)
        placed = await self._answer_from_ledger(
            session,
            intent,
            fingerprint,
            reserve=True,
            perpetual=perpetual,
            secret=secret,
            price=price,
        )
        if placed is None:
            raise ValidationFailed("hyperliquid placement could not be reserved")
        return placed

    async def cancel_order(
        self,
        session: AdapterSession,
        instrument: Instrument,
        client_order_id: str,
    ) -> ExchangeOrder:
        """Cancel one order by client id. Never retries. The adapter keeps no cancel ledger.

        After a cancel has been sent, an unclear result is always UnknownOutcome
        and repeating the cancel is safe.
        """
        self._session(session)
        if not self._trading:
            raise NotSupported("cancel_order")
        if instrument.exchange_code != self.exchange_code:
            raise ValidationFailed("instrument is not a hyperliquid instrument")
        cloid = _cloid_of(client_order_id)
        secret = _agent_secret(session)
        async with self._ledger_lock:
            entry = self._ledger.get(session.account_ref, client_order_id)
            if entry is not None and entry.state in {LedgerState.SENDING, LedgerState.UNRESOLVED}:
                raise UnknownOutcome(_UNKNOWN, entry.conclusive_after_ms)
        task = asyncio.create_task(
            self._cancel_send(session, instrument, client_order_id, cloid, secret)
        )
        self._cancel_tasks.add(task)
        task.add_done_callback(self._forget_cancel)
        return await asyncio.shield(task)

    async def cancel_all(
        self,
        session: AdapterSession,
        instrument: Instrument | None,
    ) -> CancelAllResult:
        """Cancel every open perpetual order, including website orders, by exchange order id.

        Open orders whose coin is not a perpetual of this universe are not
        cancelled. They are counted in skipped_unsupported_orders. Never retries
        a send. Raises only when nothing was sent. After any send, returns a
        per-order result. Testnet only.
        """
        self._session(session)
        if not self._trading:
            raise NotSupported("cancel_all")
        if session.environment is ExchangeEnvironment.LIVE:
            raise ValidationFailed("hyperliquid placement is testnet only")
        if instrument is not None and instrument.exchange_code != self.exchange_code:
            raise ValidationFailed("instrument is not a hyperliquid instrument")
        secret = _agent_secret(session)
        task = asyncio.create_task(self._cancel_all_send(session, instrument, secret))
        self._cancel_all_tasks.add(task)
        task.add_done_callback(self._forget_cancel_all)
        return await asyncio.shield(task)

    async def close_position(
        self,
        session: AdapterSession,
        instrument: Instrument,
        quantity: Decimal | None,
        client_order_id: str,
        position_side: PositionSide | None = None,
        max_slippage_bps: int | None = None,
    ) -> ExchangeOrder:
        """Close one net position with a reduce-only MARKET order. Never retries.

        quantity None means the full open size read at call time. A given
        quantity must be positive, on the instrument size step, and no larger
        than the open size. max_slippage_bps is required. A repeat of the same
        client id is answered from the placement ledger with no positions read
        and no second send. Testnet only.
        """
        self._session(session)
        if not self._trading:
            raise NotSupported("close_position")
        if session.environment is ExchangeEnvironment.LIVE:
            raise ValidationFailed("hyperliquid placement is testnet only")
        if instrument.exchange_code != self.exchange_code:
            raise ValidationFailed("instrument is not a hyperliquid instrument")
        _agent_secret(session)
        _cloid_of(client_order_id)
        slippage = _close_slippage(max_slippage_bps)
        if quantity is not None:
            _close_quantity_shape(quantity, instrument)
        replayed = await self._replay_close(
            session,
            instrument,
            quantity,
            client_order_id,
            position_side,
            slippage,
        )
        if replayed is not None:
            return replayed
        close_qty, order_side = await self._close_quantity_and_side(
            session,
            instrument,
            quantity,
            position_side,
        )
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
                "leverage": None,
                "max_slippage_bps": slippage,
            }
        )
        return await self.place_order(session, intent)

    async def set_leverage(
        self,
        session: AdapterSession,
        instrument: Instrument,
        leverage: int,
        margin_mode: MarginMode,
    ) -> None:
        """Set cross leverage for one instrument. Never retries. Isolated is not supported.

        Return only after activeAssetData confirms the requested cross leverage.
        An unclear result raises UnknownOutcome.
        """
        self._session(session)
        if not self._trading:
            raise NotSupported("set_leverage")
        if session.environment is ExchangeEnvironment.LIVE:
            raise ValidationFailed("hyperliquid placement is testnet only")
        if instrument.exchange_code != self.exchange_code:
            raise ValidationFailed("instrument is not a hyperliquid instrument")
        if margin_mode is not MarginMode.CROSS:
            raise NotSupported("set_leverage")
        if isinstance(leverage, bool) or not isinstance(leverage, int) or leverage < 1:
            raise ValidationFailed("leverage must be a positive whole number")
        secret = _agent_secret(session)
        task = asyncio.create_task(self._set_leverage_send(instrument, leverage, secret))
        self._leverage_tasks.add(task)
        task.add_done_callback(self._forget_leverage)
        await asyncio.shield(task)

    async def get_leverage(
        self,
        session: AdapterSession,
        instrument: Instrument,
    ) -> LeverageSetting:
        """Read live leverage from activeAssetData. Never signs.

        Uses the same read set_leverage uses to confirm. Weight 20 is assumed.
        VERIFY. An unparsable or mismatching reply raises ValidationFailed.
        """
        self._session(session)
        if instrument.exchange_code != self.exchange_code:
            raise ValidationFailed("instrument is not a hyperliquid instrument")
        parsed = await self._read_active_asset_leverage(instrument)
        if parsed.leverage_mode is LeverageType.CROSS:
            mode = MarginMode.CROSS
        elif parsed.leverage_mode is LeverageType.ISOLATED:
            mode = MarginMode.ISOLATED
        else:
            raise ValidationFailed("hyperliquid activeAssetData leverage mode could not be read")
        return LeverageSetting(leverage=parsed.leverage_value, margin_mode=mode)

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

    def _ms_now(self) -> int:
        now = self._ms_clock()
        if isinstance(now, bool) or not isinstance(now, int) or now < 0:
            raise ValidationFailed("hyperliquid placement clock is invalid")
        return now

    async def _replay_close(
        self,
        session: AdapterSession,
        instrument: Instrument,
        quantity: Decimal | None,
        client_order_id: str,
        position_side: PositionSide | None,
        slippage: int,
    ) -> ExchangeOrder | None:
        """Answer a known close id from the ledger. No positions read and no send."""
        async with self._ledger_lock:
            entry = self._ledger.get(session.account_ref, client_order_id)
            inflight = self._inflight.get((session.account_ref, client_order_id))
            if entry is None and (inflight is None or inflight.done()):
                return None
            fingerprint = None if entry is None else entry.fingerprint
        if fingerprint is None:
            raise ValidationFailed("hyperliquid placed order could not be read")
        stored_side = OrderSide(fingerprint[1])
        if position_side is PositionSide.LONG and stored_side is not OrderSide.SELL:
            raise ValidationFailed("position_side does not match the open position")
        if position_side is PositionSide.SHORT and stored_side is not OrderSide.BUY:
            raise ValidationFailed("position_side does not match the open position")
        close_qty = Decimal(fingerprint[3]) if quantity is None else quantity
        intent = OrderIntent.model_validate(
            {
                "client_order_id": client_order_id,
                "instrument": instrument,
                "order_side": stored_side,
                "order_type": OrderType.MARKET,
                "quantity": close_qty,
                "limit_price": None,
                "time_in_force": TimeInForce.IOC,
                "reduce_only": True,
                "leverage": None,
                "max_slippage_bps": slippage,
            }
        )
        return await self.place_order(session, intent)

    async def _close_quantity_and_side(
        self,
        session: AdapterSession,
        instrument: Instrument,
        quantity: Decimal | None,
        position_side: PositionSide | None,
    ) -> tuple[Decimal, OrderSide]:
        positions = await self.get_positions(session)
        matches = [
            item
            for item in positions
            if item.instrument.canonical_symbol == instrument.canonical_symbol
        ]
        if len(matches) != 1:
            raise ValidationFailed("no open position to close")
        position = matches[0]
        if position_side is not None and position_side is not position.side:
            raise ValidationFailed("position_side does not match the open position")
        if quantity is None:
            close_qty = position.size
        else:
            close_qty = _close_quantity(quantity, instrument, position.size)
        order_side = OrderSide.SELL if position.side is PositionSide.LONG else OrderSide.BUY
        return close_qty, order_side

    def _validate_intent(self, intent: OrderIntent) -> Fingerprint:
        if not isinstance(intent, OrderIntent):
            raise ValidationFailed("hyperliquid order intent is invalid")
        if intent.instrument.exchange_code != self.exchange_code:
            raise ValidationFailed("instrument is not a hyperliquid instrument")
        if intent.order_type not in self._capabilities.supported_order_types:
            raise ValidationFailed("hyperliquid order type is not supported")
        if intent.take_profit is not None or intent.stop_loss is not None:
            raise ValidationFailed("take_profit and stop_loss must be set with set_tp_sl")
        if intent.order_type is OrderType.MARKET:
            if intent.max_slippage_bps is None:
                raise ValidationFailed("a MARKET order requires max_slippage_bps")
            if intent.max_slippage_bps < 1 or intent.max_slippage_bps > 1000:
                raise ValidationFailed("max_slippage_bps must be from 1 to 1000")
            if intent.limit_price is not None:
                raise ValidationFailed("a MARKET order must not have limit_price")
            if intent.time_in_force is not TimeInForce.IOC:
                raise ValidationFailed("a MARKET order requires IOC")
        else:
            if intent.limit_price is None:
                raise ValidationFailed("a LIMIT order requires limit_price")
            if intent.time_in_force not in self._capabilities.supported_time_in_force:
                raise ValidationFailed("hyperliquid time in force is not supported")
        _cloid_of(intent.client_order_id)
        return _fingerprint(intent)

    async def _placement_preflight(
        self, intent: OrderIntent
    ) -> tuple[HyperliquidPerpetual, Decimal]:
        perpetual = await self._tradable_perpetual(intent)
        if not is_valid_size(intent.quantity, perpetual.sz_decimals):
            raise ValidationFailed("hyperliquid size is not valid for the instrument")
        await self._require_unified_account()
        if intent.order_type is OrderType.MARKET:
            return perpetual, await self._market_cap(intent, perpetual)
        if not is_valid_price(intent.limit_price, perpetual.sz_decimals):
            raise ValidationFailed("hyperliquid price is not valid for the instrument")
        if intent.limit_price is None:
            raise ValidationFailed("a LIMIT order requires limit_price")
        return perpetual, intent.limit_price

    async def _require_matching_leverage(self, intent: OrderIntent) -> None:
        """For a new client id, refuse when venue leverage does not match the intent.

        A failed info read is not a pass. ExchangeDown and RateLimited propagate.
        A reply that cannot be parsed is ValidationFailed, like the other info reads.
        """
        if intent.leverage is None:
            return
        parsed = await self._read_active_asset_leverage(intent.instrument)
        if (
            parsed.leverage_mode is not LeverageType.CROSS
            or parsed.leverage_value != intent.leverage
        ):
            raise ValidationFailed(
                f"{_LEVERAGE_DIFFERS} "
                f"(venue {parsed.leverage_value} {parsed.leverage_mode.value}, "
                f"requested {intent.leverage})"
            )

    async def _market_cap(
        self,
        intent: OrderIntent,
        perpetual: HyperliquidPerpetual,
    ) -> Decimal:
        if intent.max_slippage_bps is None:
            raise ValidationFailed("a MARKET order requires max_slippage_bps")
        raw = await self._post("allMids")
        mid = _mid_price(raw, intent.instrument.venue_symbol)
        return slippage_limit_price(
            mid,
            intent.max_slippage_bps,
            intent.order_side is OrderSide.BUY,
            perpetual.sz_decimals,
        )

    async def _answer_from_ledger(
        self,
        session: AdapterSession,
        intent: OrderIntent,
        fingerprint: Fingerprint,
        *,
        reserve: bool,
        perpetual: HyperliquidPerpetual | None = None,
        secret: SecretStr | None = None,
        price: Decimal | None = None,
    ) -> ExchangeOrder | None:
        key = (session.account_ref, intent.client_order_id)
        lookup_first = False
        task: asyncio.Task[ExchangeOrder] | None = None
        async with self._ledger_lock:
            existing = self._ledger.get(session.account_ref, intent.client_order_id)
            inflight = self._inflight.get(key)
            if inflight is not None and not inflight.done():
                if existing is not None and existing.fingerprint != fingerprint:
                    raise ValidationFailed(
                        "client order id was already used with different parameters"
                    )
                task = inflight
            elif existing is None:
                if not reserve:
                    return None
                if perpetual is None or secret is None or price is None:
                    raise ValidationFailed("hyperliquid placement could not be reserved")
                entry = self._ledger.reserve(
                    session.account_ref, intent.client_order_id, fingerprint
                )
                task = asyncio.create_task(
                    self._send_limit(session, intent, perpetual, secret, entry, price)
                )
                task.add_done_callback(lambda done, slot=key: self._forget_send(slot, done))
                self._inflight[key] = task
            else:
                if existing.fingerprint != fingerprint:
                    raise ValidationFailed(
                        "client order id was already used with different parameters"
                    )
                if existing.state is LedgerState.PLACED:
                    if existing.order is None:
                        raise ValidationFailed("hyperliquid placed order could not be read")
                    return existing.order
                if existing.state in {LedgerState.REJECTED, LedgerState.NOT_SENT}:
                    raise ValidationFailed(_ID_USED)
                if existing.state is LedgerState.SENDING:
                    raise UnknownOutcome(_UNKNOWN, existing.conclusive_after_ms)
                if existing.state is not LedgerState.UNRESOLVED:
                    raise ValidationFailed(_ID_USED)
                conclusive = existing.conclusive_after_ms
                if conclusive is None or self._ms_now() < conclusive:
                    raise UnknownOutcome(_UNKNOWN, conclusive)
                lookup_first = True
        if lookup_first:
            return await self._resolve_unresolved(session, intent, fingerprint)
        if task is None:
            return None
        return await asyncio.shield(task)

    async def _tradable_perpetual(self, intent: OrderIntent) -> HyperliquidPerpetual:
        perpetual = await self._universe_perpetual(intent.instrument)
        if not perpetual.instrument.api_tradable:
            raise ValidationFailed("hyperliquid instrument is not tradable")
        return perpetual

    async def _universe_perpetual(self, instrument: Instrument) -> HyperliquidPerpetual:
        loaded_now = False
        if not self._by_perp:
            await self._load_universe()
            loaded_now = True
        perpetual = self._by_perp.get(instrument.venue_symbol)
        if perpetual is None and not loaded_now:
            await self._load_universe()
            perpetual = self._by_perp.get(instrument.venue_symbol)
        if perpetual is None:
            raise ValidationFailed("hyperliquid instrument is unknown")
        if perpetual.instrument.canonical_symbol != instrument.canonical_symbol:
            raise ValidationFailed("hyperliquid instrument is unknown")
        return perpetual

    def _forget_cancel(self, task: asyncio.Task[ExchangeOrder]) -> None:
        self._cancel_tasks.discard(task)
        if not task.cancelled():
            task.exception()

    def _forget_leverage(self, task: asyncio.Task[None]) -> None:
        self._leverage_tasks.discard(task)
        if not task.cancelled():
            task.exception()

    def _forget_cancel_all(self, task: asyncio.Task[CancelAllResult]) -> None:
        self._cancel_all_tasks.discard(task)
        if not task.cancelled():
            task.exception()

    async def _cancel_all_send(
        self,
        session: AdapterSession,
        instrument: Instrument | None,
        secret: SecretStr,
    ) -> CancelAllResult:
        if self._skew is None or self._exchange is None or self._nonces is None:
            raise ValidationFailed("hyperliquid trading dependencies must be supplied together")
        async with self._cancel_all_lock:
            return await self._cancel_all_locked(session, instrument, secret)

    async def _cancel_all_locked(
        self,
        session: AdapterSession,
        instrument: Instrument | None,
        secret: SecretStr,
    ) -> CancelAllResult:
        if instrument is not None:
            await self._universe_perpetual(instrument)
        chosen, skipped = await self._open_orders_for_cancel(session, instrument)
        for order, _asset_index, _found in chosen:
            venue_id = order.exchange_order_id
            if not isinstance(venue_id, str) or venue_id == "":
                raise ValidationFailed("hyperliquid open order is missing a venue id")
        self._trial_cancel_all_items(chosen)
        local_unresolved = await self._ledger_unresolved(session.account_ref)
        call = _CancelCallState()
        call.skipped_unsupported_orders = skipped
        if not chosen:
            return self._cancel_all_result([], session.account_ref, local_unresolved, call)
        items: list[CancelAllItem] = []
        sent_any = False
        batches = [
            chosen[index : index + _CANCEL_ALL_BATCH]
            for index in range(0, len(chosen), _CANCEL_ALL_BATCH)
        ]
        for batch_index, batch in enumerate(batches):
            state = _CancelBatchState()
            try:
                mapped, halt = await self._cancel_all_batch(batch, secret, state, call)
            except asyncio.CancelledError:
                raise
            except (ExchangeDown, RateLimited):
                # After the first send, nothing may raise. A later batch whose
                # post_action was never attempted, or whose post_action raised
                # ExchangeDown or RateLimited, is NOT_SENT. A batch whose send
                # was started and then failed in any other way is UNKNOWN.
                if not sent_any:
                    raise
                items.extend(self._not_sent_or_drop(batches[batch_index:], call))
                return self._cancel_all_result(items, session.account_ref, local_unresolved, call)
            except Exception:
                if state.attempted:
                    items.extend(self._unknown_or_drop(batch, state.expires_after, call))
                    items.extend(self._not_sent_or_drop(batches[batch_index + 1 :], call))
                    return self._cancel_all_result(
                        items, session.account_ref, local_unresolved, call
                    )
                if not sent_any:
                    raise
                items.extend(self._not_sent_or_drop(batches[batch_index:], call))
                return self._cancel_all_result(items, session.account_ref, local_unresolved, call)
            sent_any = True
            if len(mapped) != len(batch):
                call.dropped = True
            items.extend(mapped)
            if halt:
                items.extend(self._not_sent_or_drop(batches[batch_index + 1 :], call))
                return self._cancel_all_result(items, session.account_ref, local_unresolved, call)
        return self._cancel_all_result(items, session.account_ref, local_unresolved, call)

    async def _frontend_open_order_rows(self) -> list[VenueOrder]:
        orders = self._parse(
            "frontendOpenOrders",
            parse_open_orders,
            await self._post("frontendOpenOrders", user=self._master_address),
        )
        return _flatten(orders)

    def _open_order_row(self, item: VenueOrder, instrument: Instrument) -> ExchangeOrder:
        return self._order("frontendOpenOrders", item, instrument, status=None, raw=None)

    async def _open_orders_for_cancel(
        self,
        session: AdapterSession,
        instrument: Instrument | None,
    ) -> tuple[list[_CancelTarget], int]:
        await self._require_unified_account()
        flat = await self._frontend_open_order_rows()
        if not self._by_coin:
            await self._load_universe()
        reloaded = False
        chosen: list[_CancelTarget] = []
        skipped = 0
        for item in flat:
            if item.coin not in self._by_coin and not reloaded:
                await self._load_universe()
                reloaded = True
            found = self._by_coin.get(item.coin)
            if found is None:
                if instrument is None:
                    skipped += 1
                continue
            order = self._open_order_row(item, found)
            if instrument is not None and order.instrument_symbol != instrument.canonical_symbol:
                continue
            perpetual = await self._perpetual_for_symbol(order.instrument_symbol)
            venue_id = order.exchange_order_id
            if not isinstance(venue_id, str) or venue_id == "":
                raise ValidationFailed("hyperliquid open order is missing a venue id")
            chosen.append((order, perpetual.asset_index, perpetual.instrument))
        return chosen, skipped

    def _trial_cancel_all_items(self, chosen: list[_CancelTarget]) -> None:
        try:
            for order, _asset_index, instrument in chosen:
                self._cancel_all_item(order, instrument, CancelOutcome.CANCELLED)
                self._cancel_all_item(
                    order,
                    instrument,
                    CancelOutcome.REJECTED,
                    reason="trial",
                )
                self._cancel_all_item(
                    order,
                    instrument,
                    CancelOutcome.UNKNOWN,
                    conclusive_after_ms=0,
                )
                self._cancel_all_item(
                    order,
                    instrument,
                    CancelOutcome.NOT_SENT,
                    reason=_CANCEL_ALL_NOT_SENT,
                )
        except Exception:
            raise ValidationFailed("hyperliquid open order cannot be reported") from None

    def _unknown_or_empty(
        self,
        batch: list[_CancelTarget],
        expires_after: int,
    ) -> tuple[list[CancelAllItem], bool]:
        try:
            items = self._cancel_all_unknown(batch, expires_after)
        except Exception:
            return [], True
        if len(items) != len(batch):
            return items, True
        return items, False

    def _unknown_or_drop(
        self,
        batch: list[_CancelTarget],
        expires_after: int,
        call: _CancelCallState,
    ) -> list[CancelAllItem]:
        items, dropped = self._unknown_or_empty(batch, expires_after)
        if dropped:
            call.dropped = True
        return items

    def _not_sent_or_drop(
        self,
        batches: list[list[_CancelTarget]],
        call: _CancelCallState,
    ) -> list[CancelAllItem]:
        try:
            items = self._cancel_all_not_sent(batches)
        except Exception:
            call.dropped = True
            return []
        expected = sum(len(batch) for batch in batches)
        if len(items) != expected:
            call.dropped = True
        return items

    async def _perpetual_for_symbol(self, canonical_symbol: str) -> HyperliquidPerpetual:
        if not self._by_perp:
            await self._load_universe()
        for perpetual in self._by_perp.values():
            if perpetual.instrument.canonical_symbol == canonical_symbol:
                return perpetual
        await self._load_universe()
        for perpetual in self._by_perp.values():
            if perpetual.instrument.canonical_symbol == canonical_symbol:
                return perpetual
        raise ValidationFailed("hyperliquid instrument is unknown")

    async def _ledger_unresolved(self, account_ref: str) -> bool:
        async with self._ledger_lock:
            return self._ledger.has_unresolved(account_ref)

    async def _cancel_all_batch(
        self,
        batch: list[_CancelTarget],
        secret: SecretStr,
        state: _CancelBatchState,
        call: _CancelCallState,
    ) -> tuple[list[CancelAllItem], bool]:
        if self._skew is None or self._exchange is None or self._nonces is None:
            raise ValidationFailed("hyperliquid trading dependencies must be supplied together")
        await self._skew.ensure_within_limit()
        expires_after = self._ms_now() + _EXPIRES_AFTER_MS
        state.expires_after = expires_after
        nonce = self._nonces.next(_agent_address(secret))
        action = cancel_by_oid_action(
            [
                {
                    "asset_index": asset_index,
                    "oid": _oid_param(order.exchange_order_id),
                }
                for order, asset_index, _instrument in batch
            ]
        )
        signature = sign_l1_action(
            secret,
            action,
            nonce,
            self._network,
            expires_after=expires_after,
        )
        # A batch whose send was started (post_action reached) and then failed
        # in any way is UNKNOWN, never NOT_SENT. NOT_SENT is only for batches
        # where no post_action was ever attempted, or where post_action raised
        # ExchangeDown or RateLimited.
        attempted = False
        try:
            attempted = True
            state.attempted = True
            raw = await self._exchange.post_action(action, nonce, signature, expires_after)
        except asyncio.CancelledError:
            raise
        except ExchangeRejected as error:
            try:
                return self._cancel_all_rejected(batch, _cancel_all_reason(error)), False
            except Exception:
                items, dropped = self._unknown_or_empty(batch, expires_after)
                if dropped:
                    call.dropped = True
                return items, True
        except (ExchangeDown, RateLimited):
            raise
        except Exception:
            items, dropped = self._unknown_or_empty(batch, expires_after)
            if dropped:
                call.dropped = True
            return items, False
        try:
            outcomes = parse_cancel_response(raw, len(batch))
            items: list[CancelAllItem] = []
            for (order, _asset_index, instrument), outcome in zip(batch, outcomes, strict=True):
                if isinstance(outcome, Success):
                    items.append(
                        self._cancel_all_item(order, instrument, CancelOutcome.CANCELLED)
                    )
                    continue
                if isinstance(outcome, Error):
                    items.append(
                        self._cancel_all_item(
                            order,
                            instrument,
                            CancelOutcome.REJECTED,
                            reason=_placement_venue_text(outcome.message) or None,
                        )
                    )
                    continue
                items, dropped = self._unknown_or_empty(batch, expires_after)
                if dropped:
                    call.dropped = True
                return items, False
            return items, False
        except asyncio.CancelledError:
            raise
        except Exception:
            if attempted:
                items, dropped = self._unknown_or_empty(batch, expires_after)
                if dropped:
                    call.dropped = True
                return items, True
            raise

    def _cancel_all_item(
        self,
        order: ExchangeOrder,
        instrument: Instrument,
        outcome: CancelOutcome,
        *,
        conclusive_after_ms: int | None = None,
        reason: str | None = None,
    ) -> CancelAllItem:
        conclusive = conclusive_after_ms if outcome is CancelOutcome.UNKNOWN else None
        return CancelAllItem.model_validate(
            {
                "exchange_order_id": order.exchange_order_id,
                "client_order_id": order.client_order_id,
                "instrument": instrument,
                "outcome": outcome,
                "conclusive_after_ms": conclusive,
                "reason": _cancel_all_item_reason(reason),
            }
        )

    def _cancel_all_unknown(
        self,
        batch: list[_CancelTarget],
        expires_after: int,
    ) -> list[CancelAllItem]:
        conclusive = expires_after + _CONCLUSIVE_AFTER_MS
        if isinstance(conclusive, bool) or not isinstance(conclusive, int) or conclusive < 0:
            conclusive = 0
        return [
            self._cancel_all_item(
                order,
                instrument,
                CancelOutcome.UNKNOWN,
                conclusive_after_ms=conclusive,
            )
            for order, _asset_index, instrument in batch
        ]

    def _cancel_all_rejected(
        self,
        batch: list[_CancelTarget],
        reason: str | None,
    ) -> list[CancelAllItem]:
        return [
            self._cancel_all_item(
                order,
                instrument,
                CancelOutcome.REJECTED,
                reason=reason,
            )
            for order, _asset_index, instrument in batch
        ]

    def _cancel_all_not_sent(
        self,
        batches: list[list[_CancelTarget]],
    ) -> list[CancelAllItem]:
        items: list[CancelAllItem] = []
        for batch in batches:
            for order, _asset_index, instrument in batch:
                items.append(
                    self._cancel_all_item(
                        order,
                        instrument,
                        CancelOutcome.NOT_SENT,
                        reason=_CANCEL_ALL_NOT_SENT,
                    )
                )
        return items

    def _cancel_all_result(
        self,
        items: list[CancelAllItem],
        account_ref: str,
        fallback_unresolved: bool,
        call: _CancelCallState | None = None,
    ) -> CancelAllResult:
        unresolved = fallback_unresolved
        try:
            unresolved = self._ledger.has_unresolved(account_ref)
        except Exception:
            unresolved = True
        if call is not None and call.dropped:
            unresolved = True
        skipped = 0 if call is None else call.skipped_unsupported_orders
        try:
            return CancelAllResult(
                items=items,
                local_unresolved=unresolved,
                skipped_unsupported_orders=skipped,
            )
        except Exception:
            return CancelAllResult.model_construct(
                items=items,
                local_unresolved=True,
                skipped_unsupported_orders=skipped,
            )

    async def _set_leverage_send(
        self,
        instrument: Instrument,
        leverage: int,
        secret: SecretStr,
    ) -> None:
        if self._skew is None or self._exchange is None or self._nonces is None:
            raise ValidationFailed("hyperliquid trading dependencies must be supplied together")
        perpetual = await self._universe_perpetual(instrument)
        if leverage > perpetual.instrument.max_leverage:
            raise ValidationFailed("leverage is above the instrument maximum")
        await self._skew.ensure_within_limit()
        expires_after = self._ms_now() + _EXPIRES_AFTER_MS
        nonce = self._nonces.next(_agent_address(secret))
        action = update_leverage_action(perpetual.asset_index, True, leverage)
        signature = sign_l1_action(
            secret,
            action,
            nonce,
            self._network,
            expires_after=expires_after,
        )
        conclusive = expires_after + _CONCLUSIVE_AFTER_MS
        try:
            raw = await self._exchange.post_action(action, nonce, signature, expires_after)
        except asyncio.CancelledError:
            raise
        except ExchangeRejected as error:
            raise _map_placement_rejection(error) from None
        except ExchangeDown:
            raise
        except Exception:
            raise UnknownOutcome(_UNKNOWN, conclusive) from None
        try:
            parse_update_leverage_response(raw)
        except Exception:
            raise UnknownOutcome(_UNKNOWN, conclusive) from None
        await self._confirm_leverage(instrument, leverage, conclusive)

    async def _confirm_leverage(
        self,
        instrument: Instrument,
        leverage: int,
        conclusive: int,
    ) -> None:
        try:
            parsed = await self._read_active_asset_leverage(instrument)
        except asyncio.CancelledError:
            raise
        except Exception:
            raise UnknownOutcome(_UNKNOWN, conclusive) from None
        if parsed.leverage_mode is not LeverageType.CROSS or parsed.leverage_value != leverage:
            raise UnknownOutcome(_UNKNOWN, conclusive)

    async def _read_active_asset_leverage(self, instrument: Instrument) -> ActiveAssetLeverage:
        """Fetch and parse activeAssetData. Shared by get_leverage and confirm."""
        coin = instrument.venue_symbol
        return self._parse(
            "activeAssetData",
            lambda raw: parse_active_asset_data(raw, coin),
            await self._post("activeAssetData", user=self._master_address, coin=coin),
        )

    def _credential_result(self, ok: bool, message: str) -> CredentialCheck:
        return CredentialCheck(
            ok=ok,
            withdrawal_permission_detected=None,
            permissions=["trade"],
            external_account_ref=self._master_address,
            message=message,
        )

    async def _cancel_send(
        self,
        session: AdapterSession,
        instrument: Instrument,
        client_order_id: str,
        cloid: str,
        secret: SecretStr,
    ) -> ExchangeOrder:
        if self._skew is None or self._exchange is None or self._nonces is None:
            raise ValidationFailed("hyperliquid trading dependencies must be supplied together")
        perpetual = await self._universe_perpetual(instrument)
        await self._skew.ensure_within_limit()
        expires_after = self._ms_now() + _EXPIRES_AFTER_MS
        nonce = self._nonces.next(_agent_address(secret))
        action = cancel_by_cloid_action(
            [{"asset_index": perpetual.asset_index, "client_id": cloid}]
        )
        signature = sign_l1_action(
            secret,
            action,
            nonce,
            self._network,
            expires_after=expires_after,
        )
        try:
            raw = await self._exchange.post_action(action, nonce, signature, expires_after)
        except asyncio.CancelledError:
            raise
        except ExchangeRejected:
            raise
        except RateLimited:
            raise
        except ExchangeDown:
            raise
        except Exception:
            raise UnknownOutcome(_UNKNOWN, expires_after + _CONCLUSIVE_AFTER_MS) from None
        try:
            outcomes = parse_cancel_response(raw, 1)
            outcome = outcomes[0]
            if isinstance(outcome, Success):
                found = await self._cancel_lookup(
                    session, instrument, client_order_id, expires_after
                )
                if found is None or found.status not in _TERMINAL:
                    raise UnknownOutcome(_UNKNOWN, expires_after + _CONCLUSIVE_AFTER_MS)
                await self._refresh_placed_order(session, client_order_id, found)
                return found
            if isinstance(outcome, Error):
                return await self._cancel_after_error(
                    session,
                    instrument,
                    client_order_id,
                    outcome.message,
                    expires_after,
                )
            raise UnknownOutcome(_UNKNOWN, expires_after + _CONCLUSIVE_AFTER_MS)
        except asyncio.CancelledError:
            raise
        except ExchangeRejected:
            raise
        except UnknownOutcome:
            raise UnknownOutcome(_UNKNOWN, expires_after + _CONCLUSIVE_AFTER_MS) from None
        except Exception:
            raise UnknownOutcome(_UNKNOWN, expires_after + _CONCLUSIVE_AFTER_MS) from None

    async def _cancel_lookup(
        self,
        session: AdapterSession,
        instrument: Instrument,
        client_order_id: str,
        expires_after: int,
    ) -> ExchangeOrder | None:
        try:
            return await self.get_order_by_client_id(session, instrument, client_order_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            raise UnknownOutcome(_UNKNOWN, expires_after + _CONCLUSIVE_AFTER_MS) from None

    async def _refresh_placed_order(
        self,
        session: AdapterSession,
        client_order_id: str,
        order: ExchangeOrder,
    ) -> None:
        async with self._ledger_lock:
            entry = self._ledger.get(session.account_ref, client_order_id)
            if entry is not None and entry.state is LedgerState.PLACED:
                entry.order = order

    async def _cancel_after_error(
        self,
        session: AdapterSession,
        instrument: Instrument,
        client_order_id: str,
        venue_text: str,
        expires_after: int,
    ) -> ExchangeOrder:
        found = await self._cancel_lookup(session, instrument, client_order_id, expires_after)
        if found is None:
            raise UnknownOutcome(_UNKNOWN, expires_after + _CONCLUSIVE_AFTER_MS)
        if found.status in _TERMINAL:
            await self._refresh_placed_order(session, client_order_id, found)
            return found
        if found.status in _OPENISH:
            text = safe_exchange_text(venue_text)
            raise ExchangeRejected(
                text or "hyperliquid exchange request was rejected",
                "hyperliquid",
                text,
            )
        raise UnknownOutcome(_UNKNOWN, expires_after + _CONCLUSIVE_AFTER_MS)

    def _forget_send(self, key: tuple[str, str], task: asyncio.Task[ExchangeOrder]) -> None:
        current = self._inflight.get(key)
        if current is task:
            del self._inflight[key]
        if not task.cancelled():
            task.exception()

    def _mark(
        self,
        entry: LedgerEntry,
        state: LedgerState,
        *,
        order: ExchangeOrder | None = None,
        conclusive_after_ms: int | None = None,
    ) -> None:
        entry.state = state
        entry.order = order
        if conclusive_after_ms is not None:
            entry.conclusive_after_ms = conclusive_after_ms

    def _conclusive(self, entry: LedgerEntry) -> int:
        if entry.expires_after_ms is not None:
            return entry.expires_after_ms + _CONCLUSIVE_AFTER_MS
        return self._ms_now() + _EXPIRES_AFTER_MS + _CONCLUSIVE_AFTER_MS

    async def _resolve_unresolved(
        self,
        session: AdapterSession,
        intent: OrderIntent,
        fingerprint: Fingerprint,
    ) -> ExchangeOrder:
        found = await self.get_order_by_client_id(
            session, intent.instrument, intent.client_order_id
        )
        async with self._ledger_lock:
            entry = self._ledger.get(session.account_ref, intent.client_order_id)
            if entry is None or entry.fingerprint != fingerprint:
                raise ValidationFailed(_ID_USED)
            if found is not None:
                self._mark(entry, LedgerState.PLACED, order=found)
                return found
            self._mark(entry, LedgerState.NOT_SENT)
        raise ValidationFailed(_ID_ABSENT)

    async def _send_limit(
        self,
        session: AdapterSession,
        intent: OrderIntent,
        perpetual: HyperliquidPerpetual,
        secret: SecretStr,
        entry: LedgerEntry,
        price: Decimal,
    ) -> ExchangeOrder:
        sent = False
        try:
            if self._skew is None or self._exchange is None or self._nonces is None:
                raise ValidationFailed("hyperliquid trading dependencies must be supplied together")
            await self._skew.ensure_within_limit()
            expires_after = self._ms_now() + _EXPIRES_AFTER_MS
            entry.expires_after_ms = expires_after
            nonce = self._nonces.next(_agent_address(secret))
            tif = (
                "Ioc"
                if intent.order_type is OrderType.MARKET
                else _WIRE_TIF[intent.time_in_force]
            )
            wire = order_wire(
                perpetual.asset_index,
                intent.order_side is OrderSide.BUY,
                price,
                intent.quantity,
                intent.reduce_only,
                tif,
                _cloid_of(intent.client_order_id),
            )
            action = order_action([wire])
            signature = sign_l1_action(
                secret,
                action,
                nonce,
                self._network,
                expires_after=expires_after,
            )
            sent = True
            raw = await self._exchange.post_action(action, nonce, signature, expires_after)
            order = self._order_from_reply(intent, raw)
            self._mark(entry, LedgerState.PLACED, order=order)
            return order
        except asyncio.CancelledError:
            self._mark(
                entry,
                LedgerState.UNRESOLVED,
                conclusive_after_ms=self._conclusive(entry),
            )
            raise
        except ExchangeRejected as error:
            mapped = _map_placement_rejection(error)
            self._mark(entry, LedgerState.REJECTED)
            raise mapped from None
        except (InsufficientMargin, AuthFailed):
            self._mark(entry, LedgerState.REJECTED)
            raise
        except ExchangeDown:
            # The exchange client raises ExchangeDown only for a connect failure.
            self._mark(entry, LedgerState.NOT_SENT)
            raise
        except RateLimited:
            self._mark(
                entry,
                LedgerState.UNRESOLVED,
                conclusive_after_ms=self._conclusive(entry),
            )
            raise
        except UnknownOutcome as exc:
            conclusive = self._conclusive(entry)
            self._mark(entry, LedgerState.UNRESOLVED, conclusive_after_ms=conclusive)
            raise UnknownOutcome(exc.message, conclusive) from None
        except ValidationFailed:
            if sent:
                conclusive = self._conclusive(entry)
                self._mark(entry, LedgerState.UNRESOLVED, conclusive_after_ms=conclusive)
                raise UnknownOutcome(_UNKNOWN, conclusive) from None
            self._mark(entry, LedgerState.NOT_SENT)
            raise
        except Exception as exc:
            mapped = self.map_error(exc)
            if sent:
                conclusive = self._conclusive(entry)
                self._mark(entry, LedgerState.UNRESOLVED, conclusive_after_ms=conclusive)
                if isinstance(mapped, RateLimited):
                    raise mapped from None
                raise UnknownOutcome(_UNKNOWN, conclusive) from None
            self._mark(entry, LedgerState.NOT_SENT)
            raise mapped from None

    def _order_from_reply(self, intent: OrderIntent, raw: object) -> ExchangeOrder:
        outcomes = parse_order_response(raw, 1)
        outcome = outcomes[0]
        if isinstance(outcome, Waiting):
            raise UnknownOutcome(_UNKNOWN)
        if isinstance(outcome, Error):
            raise _placement_error_from_text(outcome.message)
        if isinstance(outcome, Resting):
            if outcome.cloid is not None and outcome.cloid != _cloid_of(intent.client_order_id):
                raise UnknownOutcome(_UNKNOWN)
            if _is_ioc(intent):
                raise UnknownOutcome(_UNKNOWN)
            return self._placed_order(
                intent,
                exchange_order_id=str(outcome.oid),
                status=OrderStatus.OPEN,
                quantity=intent.quantity,
                filled_quantity=Decimal("0"),
                average_price=None,
                raw_status="resting",
            )
        if isinstance(outcome, Filled):
            if outcome.cloid is not None and outcome.cloid != _cloid_of(intent.client_order_id):
                raise UnknownOutcome(_UNKNOWN)
            if outcome.total_size <= 0 or outcome.total_size > intent.quantity:
                raise UnknownOutcome(_UNKNOWN)
            if outcome.total_size == intent.quantity:
                status = OrderStatus.FILLED
                raw_status = "filled"
            elif _is_ioc(intent):
                status = OrderStatus.CANCELLED
                raw_status = "filled_partial"
            else:
                status = OrderStatus.UNKNOWN
                raw_status = "filled_partial"
            return self._placed_order(
                intent,
                exchange_order_id=str(outcome.oid),
                status=status,
                quantity=intent.quantity,
                filled_quantity=outcome.total_size,
                average_price=outcome.average_price,
                raw_status=raw_status,
            )
        raise UnknownOutcome(_UNKNOWN)

    def _placed_order(
        self,
        intent: OrderIntent,
        *,
        exchange_order_id: str,
        status: OrderStatus,
        quantity: Decimal,
        filled_quantity: Decimal,
        average_price: Decimal | None,
        raw_status: str,
    ) -> ExchangeOrder:
        return self._model(
            "order",
            ExchangeOrder,
            {
                "exchange_order_id": exchange_order_id,
                "client_order_id": intent.client_order_id,
                "instrument_symbol": intent.instrument.canonical_symbol,
                "order_side": intent.order_side,
                "order_type": intent.order_type,
                "reduce_only": intent.reduce_only,
                "limit_price": intent.limit_price,
                "time_in_force": intent.time_in_force,
                "created_at": None,
                "status": status,
                "quantity": quantity,
                "filled_quantity": filled_quantity,
                "average_price": average_price,
                "raw_status": raw_status,
            },
        )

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
        if self._account_ref is None:
            self._account_ref = session.account_ref
        elif session.account_ref != self._account_ref:
            raise ValidationFailed("hyperliquid adapter is bound to a different account")

    async def _require_unified_account(self) -> None:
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
        self._by_perp = {item.instrument.venue_symbol: item for item in rows}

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
                "client_order_id": _client_id_from_cloid(order.cloid),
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


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _cloid_of(client_order_id: str) -> str:
    if not isinstance(client_order_id, str) or _CLIENT_ID.fullmatch(client_order_id) is None:
        raise ValidationFailed("hyperliquid client order id is not a valid cloid")
    return "0x" + client_order_id


def _client_id_from_cloid(cloid: str | None) -> str | None:
    """Surface a venue cloid only when it is exactly 0x plus 32 lowercase hex."""
    if not isinstance(cloid, str) or _VENUE_CLOID.fullmatch(cloid) is None:
        return None
    return cloid[2:]


def _cancel_all_item_reason(reason: str | None) -> str | None:
    if not isinstance(reason, str) or reason == "":
        return None
    return reason


def _cancel_all_reason(error: ExchangeRejected) -> str | None:
    text = _placement_venue_text(error.message)
    if text == "":
        text = _placement_venue_text(error.exchange_text)
    return text or None


def _placement_venue_text(value: object) -> str:
    """Keep a short venue reason and hide every 0x hex run."""
    text = safe_exchange_text(value)
    text = text.replace("0x...", "0x<redacted>")
    return _OX_HEX.sub("0x<redacted>", text)


def _placement_hint(text: object) -> TradingError | None:
    raw = text if isinstance(text, str) else ""
    lowered = raw.lower()
    if "insufficient margin" in lowered:
        return InsufficientMargin(_MARGIN)
    if "api wallet" in lowered and "does not exist" in lowered:
        return AuthFailed(_AUTH)
    return None


def _redact_placement_hex(value: object) -> str:
    """Hide 0x hex runs. Leave every other character unchanged."""
    if not isinstance(value, str):
        return ""
    return _OX_HEX.sub("0x<redacted>", value)


def _placement_error_from_text(text: object) -> TradingError:
    hinted = _placement_hint(text)
    if hinted is not None:
        return hinted
    kept = _placement_venue_text(text if isinstance(text, str) else "")
    return ExchangeRejected(
        kept or "hyperliquid exchange request was rejected",
        "hyperliquid",
        kept,
    )


def _map_placement_rejection(error: ExchangeRejected) -> TradingError:
    hinted = _placement_hint(error.message)
    if hinted is not None:
        return hinted
    message = _redact_placement_hex(error.message)
    exchange_text = (
        _redact_placement_hex(error.exchange_text)
        if isinstance(error.exchange_text, str)
        else error.exchange_text
    )
    return ExchangeRejected(
        message or "hyperliquid exchange request was rejected",
        error.exchange_code,
        exchange_text,
    )


def _agent_secret(session: AdapterSession) -> SecretStr:
    secret = session.secrets.get(AGENT_SECRET_NAME)
    if not isinstance(secret, SecretStr):
        raise ValidationFailed("hyperliquid agent key is missing")
    return secret


def _agent_address(secret: SecretStr) -> str:
    try:
        return Account.from_key(secret.get_secret_value()).address
    except Exception:
        raise ValidationFailed("signing key is invalid") from None


def _valid_until_ms(agent: ExtraAgent) -> int:
    delta = agent.valid_until - _EPOCH
    return (delta.days * 86_400_000) + (delta.seconds * 1000) + (delta.microseconds // 1000)


def _agent_missing_valid_until(raw: object, agent_address: str) -> bool:
    if not isinstance(raw, list):
        return False
    for item in raw:
        if not isinstance(item, dict):
            continue
        address = item.get("address")
        if isinstance(address, str) and address.lower() == agent_address.lower():
            return "validUntil" not in item or item.get("validUntil") is None
    return False


def _is_ioc(intent: OrderIntent) -> bool:
    return intent.order_type is OrderType.MARKET or intent.time_in_force is TimeInForce.IOC


def _mid_price(raw: object, coin: str) -> Decimal:
    if not isinstance(raw, dict):
        raise ValidationFailed("hyperliquid allMids response could not be read")
    if coin not in raw:
        raise ValidationFailed("hyperliquid mid price is missing")
    try:
        mid = parse_decimal(raw[coin])
    except (TypeError, ValueError, ValidationFailed):
        raise ValidationFailed("hyperliquid mid price could not be read") from None
    if mid <= 0:
        raise ValidationFailed("hyperliquid mid price is not usable")
    return mid


def _close_slippage(max_slippage_bps: object) -> int:
    if max_slippage_bps is None:
        raise ValidationFailed("close_position requires max_slippage_bps")
    if isinstance(max_slippage_bps, bool) or not isinstance(max_slippage_bps, int):
        raise ValidationFailed("max_slippage_bps must be a whole number")
    if max_slippage_bps < 1 or max_slippage_bps > 1000:
        raise ValidationFailed("max_slippage_bps must be from 1 to 1000")
    return max_slippage_bps


def _close_quantity_shape(quantity: object, instrument: Instrument) -> Decimal:
    if isinstance(quantity, bool) or not isinstance(quantity, Decimal):
        raise ValidationFailed("close quantity must be a decimal")
    if not quantity.is_finite() or quantity <= 0:
        raise ValidationFailed("close quantity must be positive")
    steps = quantity / instrument.lot_size
    if steps != steps.to_integral_value():
        raise ValidationFailed("close quantity is not on the instrument size step")
    return quantity


def _close_quantity(quantity: object, instrument: Instrument, open_size: Decimal) -> Decimal:
    close_qty = _close_quantity_shape(quantity, instrument)
    if close_qty > open_size:
        raise ValidationFailed("close quantity is larger than the open position")
    return close_qty


def _fingerprint(intent: OrderIntent) -> Fingerprint:
    if intent.order_type is OrderType.MARKET:
        price = "" if intent.max_slippage_bps is None else f"slip:{intent.max_slippage_bps}"
    else:
        price = "" if intent.limit_price is None else format(intent.limit_price, "f")
    return (
        intent.instrument.canonical_symbol,
        intent.order_side.value,
        intent.order_type.value,
        format(intent.quantity, "f"),
        price,
        intent.time_in_force.value,
        intent.reduce_only,
        "" if intent.leverage is None else str(intent.leverage),
    )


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


def _trading_capabilities() -> ExchangeCapabilities:
    return ExchangeCapabilities.model_validate(
        {
            "exchange_code": "hyperliquid",
            "supported_order_types": [OrderType.LIMIT, OrderType.MARKET],
            "supported_time_in_force": [TimeInForce.GTC, TimeInForce.IOC, TimeInForce.ALO],
            "supports_reduce_only": True,
            "supports_post_only": True,
            "tp_sl_style": TpSlStyle.NONE,
            "position_modes": [PositionMode.ONE_WAY],
            "margin_modes": [MarginMode.CROSS, MarginMode.ISOLATED],
            "supports_leverage_per_side": False,
            "supports_client_order_id": True,
            "supports_order_lookup_by_client_id": True,
            "supports_cancel_all": True,
            "supports_set_leverage": True,
            "supports_tp_sl": False,
            "supports_private_stream": False,
            "supports_close_position": True,
            "max_orders_per_batch": 1,
            "has_testnet": True,
            "market_order_style": MarketOrderStyle.IOC_LIMIT_WITH_SLIPPAGE,
            "enforce_price_tick_in_engine": False,
            "credential_style": CredentialStyle.AGENT_WALLET,
            "withdrawal_permission_detectable": False,
            "requires_kyc_for_trading": False,
            "read_only": False,
            "max_open_orders_per_account": None,
            "matrix_reviewed_on": "2026-12-18",
            "notes": (
                "Testnet limit and market placement, cancel by client id, cancel_all, "
                "and close_position. set_leverage is cross only. TP/SL comes later. "
                "The $10 minimum is left to the exchange."
            ),
        }
    )


def _rate_limits(*, trading: bool = False) -> RateLimitConfig:
    """Declared budget from the matrix. The live bucket stays in the info client.

    place_order weight 63 is the cold-cache MARKET worst case when
    intent.leverage is set: meta 20, userAbstraction 20, allMids 2,
    activeAssetData 20, and the exchange action 1. Orders without leverage
    stay at 43. LIMIT skips allMids. A warm cache skips the cached info calls.
    cancel_order weight 43 is the cold-cache worst case: meta 20, action 1,
    then lookup userAbstraction 20 and orderStatus 2.
    validate_credentials weight 40 is userAbstraction 20 plus extraAgents 20.
    set_leverage weight 41 is meta 20, the exchange action 1, and
    activeAssetData 20.
    get_leverage weight 20 is the activeAssetData read. VERIFY.
    cancel_all weight is the open-orders read, meta, and one action per
    batch of 50, each weighing 1 plus floor(batch length / 40). The declared
    worst case assumes the official 5,000 open-order cap. VERIFY.
    close_position weight is the positions read plus the place_order worst
    case. VERIFY.
    """
    weights = {
        "ping": info_weight("allMids"),
        "list_instruments": info_weight("meta"),
        "get_balances": info_weight("userAbstraction")
        + info_weight("spotClearinghouseState")
        + info_weight("clearinghouseState"),
        "get_positions": info_weight("userAbstraction") + info_weight("clearinghouseState"),
        "get_open_orders": info_weight("userAbstraction") + info_weight("frontendOpenOrders"),
        "get_leverage": _GET_LEVERAGE_WEIGHT,
        "get_order_by_venue_id": info_weight("userAbstraction") + info_weight("orderStatus"),
        "get_fills": info_weight("userAbstraction") + info_weight("userFillsByTime"),
        "get_funding_payments": info_weight("userAbstraction") + info_weight("userFunding"),
    }
    if trading:
        weights["get_order_by_client_id"] = info_weight("userAbstraction") + info_weight(
            "orderStatus"
        )
        weights["place_order"] = _PLACE_ORDER_WEIGHT
        weights["cancel_order"] = _CANCEL_ORDER_WEIGHT
        weights["cancel_all"] = _CANCEL_ALL_WEIGHT
        weights["close_position"] = _CLOSE_POSITION_WEIGHT
        weights["set_leverage"] = _SET_LEVERAGE_WEIGHT
        weights["validate_credentials"] = _VALIDATE_WEIGHT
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
