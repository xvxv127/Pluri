"""Pure order preview. No I/O and no clock."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID

from pluri_api.credentials.store import CredentialMetadata
from pluri_api.domain.enums import (
    AccountStatus,
    ExchangeEnvironment,
    OrderSide,
    OrderType,
    TimeInForce,
)
from pluri_api.engine.guardrails import GuardrailConfig
from pluri_api.markets.service import MarketRow, MarketSnapshot
from pluri_api.orders.sizing import size_from_notional

INSTRUMENT_NOT_TRADABLE = "INSTRUMENT_NOT_TRADABLE"
PRICE_UNAVAILABLE = "PRICE_UNAVAILABLE"
ACCOUNT_NOT_FOUND = "ACCOUNT_NOT_FOUND"
ACCOUNT_NOT_ACTIVE = "ACCOUNT_NOT_ACTIVE"
AGENT_EXPIRED = "AGENT_EXPIRED"
ENVIRONMENT_NOT_ALLOWED = "ENVIRONMENT_NOT_ALLOWED"
BELOW_MIN_SIZE = "BELOW_MIN_SIZE"
ABOVE_MAX_ORDER_NOTIONAL = "ABOVE_MAX_ORDER_NOTIONAL"
BELOW_MIN_NOTIONAL = "BELOW_MIN_NOTIONAL"
LIMIT_TOO_FAR = "LIMIT_TOO_FAR"

_GUARDRAILS = GuardrailConfig()
_BPS = Decimal("10000")
_MIN_ACCOUNTS = 1
_MAX_ACCOUNTS = 20
_DEFAULT_SLIPPAGE_BPS = 100
_MAX_SLIPPAGE_BPS = 1000
_INVALID_DRAFT = "order draft is invalid"


@dataclass(frozen=True)
class PlanConfig:
    now_ms: int
    max_order_notional: Decimal = _GUARDRAILS.max_order_notional_usd
    # VERIFY: Hyperliquid docs for the minimum order value. Third-party notes
    # mention 10 USD; that figure is not confirmed in the official docs here.
    min_order_notional: Decimal = Decimal("10")
    max_limit_distance_bps: int = _GUARDRAILS.max_limit_distance_bps


@dataclass(frozen=True)
class OrderRequestDraft:
    symbol: str
    side: OrderSide
    order_type: OrderType
    notional_usd: Decimal
    limit_price: Decimal | None
    time_in_force: TimeInForce
    max_slippage_bps: int | None
    account_ids: tuple[UUID, ...]
    exchange_code: str = "hyperliquid"
    environment: str = "testnet"


@dataclass(frozen=True)
class AccountPlan:
    account_id: UUID
    label: str | None
    account_status: AccountStatus | None
    quantity: Decimal
    reference_price: Decimal | None
    estimated_notional: Decimal
    checks: tuple[str, ...]


@dataclass(frozen=True)
class OrderPlan:
    symbol: str
    side: OrderSide
    order_type: OrderType
    reference_price: Decimal | None
    accounts: tuple[AccountPlan, ...]
    ok: bool
    fetched_at_ms: int


def plan_order(
    draft: OrderRequestDraft,
    snapshot: MarketSnapshot,
    accounts: list[CredentialMetadata],
    config: PlanConfig,
) -> OrderPlan:
    _validate_draft(draft)
    unique_ids = _unique_account_ids(draft.account_ids)
    if len(unique_ids) < _MIN_ACCOUNTS or len(unique_ids) > _MAX_ACCOUNTS:
        raise ValueError(_INVALID_DRAFT)

    market = _market_for(snapshot, draft.symbol)
    mid = None if market is None else market.mid
    tradable = market is not None and market.tradable
    size_price = _size_price(draft, mid)
    by_id = {row.account_id: row for row in accounts}
    planned = tuple(
        _plan_account(
            account_id,
            by_id.get(account_id),
            draft,
            market,
            mid,
            tradable,
            size_price,
            config,
        )
        for account_id in unique_ids
    )
    return OrderPlan(
        symbol=draft.symbol,
        side=draft.side,
        order_type=draft.order_type,
        reference_price=mid,
        accounts=planned,
        ok=all(item.checks == () for item in planned),
        fetched_at_ms=snapshot.fetched_at_ms,
    )


def _validate_draft(draft: OrderRequestDraft) -> None:
    if draft.order_type is OrderType.LIMIT:
        if draft.limit_price is None or draft.limit_price <= 0:
            raise ValueError(_INVALID_DRAFT)
        if draft.max_slippage_bps is not None:
            raise ValueError(_INVALID_DRAFT)
        return
    if draft.order_type is not OrderType.MARKET:
        raise ValueError(_INVALID_DRAFT)
    if draft.limit_price is not None:
        raise ValueError(_INVALID_DRAFT)
    if draft.time_in_force is TimeInForce.ALO:
        raise ValueError(_INVALID_DRAFT)
    slippage = default_slippage_bps(draft.order_type, draft.max_slippage_bps)
    if slippage is None:
        raise ValueError(_INVALID_DRAFT)
    if isinstance(slippage, bool) or not isinstance(slippage, int):
        raise ValueError(_INVALID_DRAFT)
    if slippage < 1 or slippage > _MAX_SLIPPAGE_BPS:
        raise ValueError(_INVALID_DRAFT)


def _unique_account_ids(account_ids: tuple[UUID, ...]) -> tuple[UUID, ...]:
    seen: list[UUID] = []
    for account_id in account_ids:
        if account_id not in seen:
            seen.append(account_id)
    return tuple(seen)


def _market_for(snapshot: MarketSnapshot, symbol: str) -> MarketRow | None:
    for row in snapshot.markets:
        if row.symbol == symbol:
            return row
    return None


def _size_price(draft: OrderRequestDraft, mid: Decimal | None) -> Decimal | None:
    if draft.order_type is OrderType.LIMIT:
        return draft.limit_price
    return mid


def _plan_account(
    account_id: UUID,
    meta: CredentialMetadata | None,
    draft: OrderRequestDraft,
    market: MarketRow | None,
    mid: Decimal | None,
    tradable: bool,
    size_price: Decimal | None,
    config: PlanConfig,
) -> AccountPlan:
    if meta is None:
        return AccountPlan(
            account_id=account_id,
            label=None,
            account_status=None,
            quantity=Decimal("0"),
            reference_price=None,
            estimated_notional=Decimal("0"),
            checks=(ACCOUNT_NOT_FOUND,),
        )

    checks: list[str] = []
    if not tradable:
        checks.append(INSTRUMENT_NOT_TRADABLE)
    if mid is None or mid <= 0:
        checks.append(PRICE_UNAVAILABLE)
    if (
        meta.account_status is not AccountStatus.ACTIVE
        or meta.credential_status != "ACTIVE"
    ):
        checks.append(ACCOUNT_NOT_ACTIVE)
    if meta.agent_valid_until_ms is not None and meta.agent_valid_until_ms <= config.now_ms:
        checks.append(AGENT_EXPIRED)
    if meta.environment is not ExchangeEnvironment.TESTNET:
        checks.append(ENVIRONMENT_NOT_ALLOWED)

    quantity = Decimal("0")
    estimated = Decimal("0")
    if (
        market is not None
        and size_price is not None
        and size_price > 0
        and draft.notional_usd > 0
    ):
        quantity = size_from_notional(draft.notional_usd, size_price, market.size_decimals)
        estimated = quantity * size_price
    if quantity == 0:
        checks.append(BELOW_MIN_SIZE)
    if draft.notional_usd > config.max_order_notional:
        checks.append(ABOVE_MAX_ORDER_NOTIONAL)
    if estimated < config.min_order_notional:
        checks.append(BELOW_MIN_NOTIONAL)
    if (
        draft.order_type is OrderType.LIMIT
        and draft.limit_price is not None
        and mid is not None
        and mid > 0
        and _distance_bps(draft.limit_price, mid) > config.max_limit_distance_bps
    ):
        checks.append(LIMIT_TOO_FAR)

    return AccountPlan(
        account_id=account_id,
        label=meta.label,
        account_status=meta.account_status,
        quantity=quantity,
        reference_price=mid,
        estimated_notional=estimated,
        checks=tuple(checks),
    )


def _distance_bps(price: Decimal, reference: Decimal) -> Decimal:
    return (abs(price - reference) / reference) * _BPS


def default_slippage_bps(order_type: OrderType, value: int | None) -> int | None:
    if order_type is OrderType.MARKET:
        return _DEFAULT_SLIPPAGE_BPS if value is None else value
    return value
