"""Pure parsers for recorded Hyperliquid account responses.

Input is already-decoded JSON. No network, no clock, and no adapter wiring.
Coins stay plain strings. Mapping them to instruments is the adapter's job.

OTHER and UNKNOWN_OID are unresolved. Callers must never treat them as final.
"""

import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum

from pluri_api.domain.errors import ValidationFailed
from pluri_api.domain.models import DomainModel
from pluri_api.domain.money import parse_decimal


class AccountMode(StrEnum):
    """How the account holds equity. Only the recorded unified mode is supported."""

    UNIFIED = "unifiedAccount"


class BookSide(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class PositionDirection(StrEnum):
    LONG = "LONG"
    SHORT = "SHORT"


class LeverageType(StrEnum):
    CROSS = "cross"
    ISOLATED = "isolated"


@dataclass(frozen=True)
class ActiveAssetLeverage:
    """Leverage read from activeAssetData. Other reply keys are ignored."""

    coin: str
    leverage_mode: LeverageType
    leverage_value: int


class VenueOrderState(StrEnum):
    """Mapped order state.

    OTHER and UNKNOWN_OID are unresolved. Callers must never treat them as final.
    UNKNOWN_OID means the id is not on this account.
    """

    OPEN = "OPEN"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELED = "CANCELED"
    REJECTED = "REJECTED"
    OTHER = "OTHER"
    UNKNOWN_OID = "UNKNOWN_OID"


_LIVE_STATES = frozenset({VenueOrderState.OPEN, VenueOrderState.PARTIALLY_FILLED})


class TokenBalance(DomainModel):
    """One spot token. total and hold are separate; hold is not spendable equity."""

    coin: str
    token_index: int
    total: Decimal
    hold: Decimal
    entry_ntl: Decimal


class SpotBalances(DomainModel):
    """spotClearinghouseState.

    available_after_maintenance is the exchange map, not total minus hold.
    The meaning of hold is unverified (VERIFY).
    """

    balances: tuple[TokenBalance, ...]
    available_after_maintenance: tuple[tuple[int, Decimal], ...]

    def amount_for(self, token: int) -> Decimal | None:
        """Maintenance amount for one token index, or None when it is absent."""
        if isinstance(token, bool) or not isinstance(token, int):
            raise ValidationFailed(
                "spotClearinghouseState.tokenToAvailableAfterMaintenance: expected an integer"
            )
        for index, amount in self.available_after_maintenance:
            if index == token:
                return amount
        return None


class MarginSummary(DomainModel):
    account_value: Decimal
    total_ntl_pos: Decimal
    total_raw_usd: Decimal
    total_margin_used: Decimal


class CumFundingPaid(DomainModel):
    """Funding on one position. Positive means the account PAID (observed)."""

    all_time: Decimal
    since_open: Decimal
    since_change: Decimal


class PerpPosition(DomainModel):
    coin: str
    szi: Decimal
    side: PositionDirection
    size: Decimal
    entry_price: Decimal
    position_value: Decimal
    unrealized_pnl: Decimal
    return_on_equity: Decimal
    liquidation_price: Decimal | None
    margin_used: Decimal
    max_leverage: int
    leverage_mode: LeverageType
    leverage_value: int
    cum_funding_paid: CumFundingPaid


class PerpState(DomainModel):
    """clearinghouseState.

    perps_account_value: for unified accounts this is only the perps view,
    never total equity.
    """

    perps_account_value: Decimal
    margin_summary: MarginSummary
    cross_margin_summary: MarginSummary
    cross_maintenance_margin_used: Decimal
    withdrawable: Decimal
    positions: tuple[PerpPosition, ...]
    time: datetime


class VenueOrder(DomainModel):
    """One frontend order, including trigger orders. Nothing in the list is dropped."""

    coin: str
    side: BookSide
    limit_price: Decimal
    remaining_size: Decimal
    original_size: Decimal
    oid: int
    timestamp: datetime
    order_type: str
    tif: str
    is_trigger: bool
    trigger_px: Decimal
    trigger_condition: str
    reduce_only: bool
    cloid: str | None
    is_position_tpsl: bool
    children: tuple["VenueOrder", ...]


class OrderStatusResult(DomainModel):
    """A known order plus its mapped state, or an explicit unknown order id.

    raw_status is the exchange's exact string, or None for UNKNOWN_OID.
    filled_size is the original size minus the remaining size.
    """

    state: VenueOrderState
    raw_status: str | None = None
    order: VenueOrder | None = None
    status_time: datetime | None = None
    filled_size: Decimal | None = None


class Fill(DomainModel):
    coin: str
    px: Decimal
    sz: Decimal
    side: BookSide
    time: datetime
    start_position: Decimal
    direction: str
    closed_pnl: Decimal
    hash: str
    oid: int
    is_taker: bool
    fee: Decimal
    fee_token: str
    tid: int
    twap_id: int | None
    cloid: str | None = None


class FundingPayment(DomainModel):
    """One userFunding row.

    amount_received is positive when the account received and negative when it
    PAID (observed: delta.usdc = -0.000111 when paying).
    """

    time: datetime
    hash: str
    coin: str
    amount_received: Decimal
    szi: Decimal
    funding_rate: Decimal
    n_samples: int | None


class RateLimit(DomainModel):
    cum_volume: Decimal
    requests_used: int
    requests_cap: int
    requests_surplus: int


class ExtraAgent(DomainModel):
    """One extraAgents entry.

    extraAgents is not on the official info pages (VERIFY). valid_until is when
    the API wallet stops being valid.
    """

    name: str
    address: str
    valid_until: datetime


class UserFeeRates(DomainModel):
    taker: Decimal
    maker: Decimal
    spot_taker: Decimal
    spot_maker: Decimal


def parse_active_asset_data(raw: object, expected_coin: str) -> ActiveAssetLeverage:
    """Read leverage from an activeAssetData reply.

    The reply must be an object whose coin equals expected_coin and whose
    leverage is {type in {cross, isolated}, value a whole number >= 1}.
    Other keys are ignored: isolated replies may carry extra fields.
    """
    if not isinstance(expected_coin, str) or expected_coin == "":
        raise ValidationFailed("activeAssetData: expected coin is invalid")
    entry = _object(raw, "activeAssetData")
    coin = _text(_required(entry, "coin", "activeAssetData"), "activeAssetData.coin")
    if coin != expected_coin:
        raise ValidationFailed("activeAssetData.coin: coin does not match")
    leverage = _object(
        _required(entry, "leverage", "activeAssetData"),
        "activeAssetData.leverage",
    )
    mode = _leverage_type(
        _required(leverage, "type", "activeAssetData.leverage"),
        "activeAssetData.leverage.type",
    )
    value = _whole(
        _required(leverage, "value", "activeAssetData.leverage"),
        "activeAssetData.leverage.value",
        minimum=1,
    )
    return ActiveAssetLeverage(coin=coin, leverage_mode=mode, leverage_value=value)


def parse_account_abstraction(raw: object) -> AccountMode:
    """Map a userAbstraction value. Other modes are refused: equity is not safe yet."""
    if raw == AccountMode.UNIFIED.value:
        return AccountMode.UNIFIED
    raise ValidationFailed("account mode is not supported yet")


def parse_spot_balances(raw: object) -> SpotBalances:
    """Parse spotClearinghouseState. Hold is kept as its own field."""
    entry = _object(raw, "spotClearinghouseState")
    balances_raw = _list(
        _required(entry, "balances", "spotClearinghouseState"),
        "spotClearinghouseState.balances",
    )
    balances = tuple(
        _token_balance(item, f"spotClearinghouseState.balances[{index}]")
        for index, item in enumerate(balances_raw)
    )
    available = _available_after_maintenance(
        _required(entry, "tokenToAvailableAfterMaintenance", "spotClearinghouseState"),
    )
    return SpotBalances(balances=balances, available_after_maintenance=available)


def unified_equity_usdc(balances: SpotBalances, mode: AccountMode) -> Decimal:
    """USDC total for a unified account. This does not subtract hold.

    A non-zero balance in any other coin is refused. Multi-asset collateral
    is not supported yet.
    """
    if mode is not AccountMode.UNIFIED:
        raise ValidationFailed("account mode is not supported yet")
    if not isinstance(balances, SpotBalances):
        raise ValidationFailed("spotClearinghouseState: expected spot balances")
    for index, balance in enumerate(balances.balances):
        if balance.coin != "USDC" and balance.total != 0:
            raise ValidationFailed(
                f"spotClearinghouseState.balances[{index}]: a non-USDC balance is not supported yet"
            )
    usdc = [balance for balance in balances.balances if balance.coin == "USDC"]
    if len(usdc) != 1:
        raise ValidationFailed("spotClearinghouseState.balances: expected one USDC balance")
    return usdc[0].total


def parse_perp_state(raw: object) -> PerpState:
    """Parse clearinghouseState. A position with szi of zero is skipped."""
    entry = _object(raw, "clearinghouseState")
    margin = _margin_summary(
        _required(entry, "marginSummary", "clearinghouseState"),
        "clearinghouseState.marginSummary",
    )
    positions_raw = _list(
        _required(entry, "assetPositions", "clearinghouseState"),
        "assetPositions",
    )
    positions: list[PerpPosition] = []
    for index, item in enumerate(positions_raw):
        position = _perp_position(item, f"assetPositions[{index}]")
        if position is not None:
            positions.append(position)
    return PerpState(
        perps_account_value=margin.account_value,
        margin_summary=margin,
        cross_margin_summary=_margin_summary(
            _required(entry, "crossMarginSummary", "clearinghouseState"),
            "clearinghouseState.crossMarginSummary",
        ),
        cross_maintenance_margin_used=_decimal(
            _required(entry, "crossMaintenanceMarginUsed", "clearinghouseState"),
            "clearinghouseState.crossMaintenanceMarginUsed",
        ),
        withdrawable=_decimal(
            _required(entry, "withdrawable", "clearinghouseState"),
            "clearinghouseState.withdrawable",
        ),
        positions=tuple(positions),
        time=_millis(_required(entry, "time", "clearinghouseState"), "clearinghouseState.time"),
    )


def parse_open_orders(raw: object) -> list[VenueOrder]:
    """Parse frontendOpenOrders. The thinner openOrders payload is not accepted.

    A resting order must still have size left. Remaining size zero is refused.
    """
    rows = _list(raw, "frontendOpenOrders")
    orders = [
        _venue_order(item, f"frontendOpenOrders[{index}]")
        for index, item in enumerate(rows)
    ]
    for index, order in enumerate(orders):
        if order.remaining_size <= 0:
            raise ValidationFailed(
                f"frontendOpenOrders[{index}].sz: expected a positive remaining size"
            )
    return orders


def parse_order_status(raw: object) -> OrderStatusResult:
    """Parse an orderStatus reply, including an unknown order id."""
    entry = _object(raw, "orderStatus")
    status = _required(entry, "status", "orderStatus")
    if status == "unknownOid":
        return OrderStatusResult(state=VenueOrderState.UNKNOWN_OID)
    if status != "order":
        raise ValidationFailed("orderStatus.status: order status is not supported yet")
    body = _object(_required(entry, "order", "orderStatus"), "orderStatus.order")
    order = _venue_order(_required(body, "order", "orderStatus.order"), "orderStatus.order.order")
    return _status_result(
        _required(body, "status", "orderStatus.order"),
        order,
        "orderStatus.order.status",
        _millis(
            _required(body, "statusTimestamp", "orderStatus.order"),
            "orderStatus.order.statusTimestamp",
        ),
    )


def parse_historical_orders(raw: object) -> list[OrderStatusResult]:
    """One state per oid. Anything except OPEN or PARTIALLY_FILLED beats a live row.

    Rows are a log, not a unique list. Market orders repeat an oid with the
    same statusTimestamp, so timestamps are never used to order those rows.
    Among the rows that beat a live row, the latest statusTimestamp wins.
    Two different such states at the same timestamp are an error.
    OTHER beats a live row, but it is unresolved and must not be treated as final.
    Newest winning timestamp first. Equal timestamps use the higher oid.
    """
    rows = _list(raw, "historicalOrders")
    grouped: dict[int, list[OrderStatusResult]] = {}
    for index, item in enumerate(rows):
        parsed = _historical_row(item, f"historicalOrders[{index}]")
        order = parsed.order
        if order is None:
            raise ValidationFailed(f"historicalOrders[{index}]: winning row is incomplete")
        grouped.setdefault(order.oid, []).append(parsed)
    chosen = [_winning_row(group) for group in grouped.values()]
    chosen.sort(key=_newest_key, reverse=True)
    return chosen


def parse_fills(raw: object) -> list[Fill]:
    """Parse userFills or userFillsByTime. Order is the exchange's order.

    The same tid with the same content is one fill. The same tid with different
    content is an error.
    """
    rows = _list(raw, "fills")
    found: dict[int, Fill] = {}
    kept: list[Fill] = []
    for index, item in enumerate(rows):
        fill = _fill(item, f"fills[{index}]")
        previous = found.get(fill.tid)
        if previous is None:
            found[fill.tid] = fill
            kept.append(fill)
        elif previous != fill:
            raise ValidationFailed(
                f"fills[{index}].tid: one trade id appears twice with different content"
            )
    return kept


def parse_funding(raw: object) -> list[FundingPayment]:
    """Parse userFunding. amount_received uses the userFunding sign, not cumFunding."""
    rows = _list(raw, "userFunding")
    return [_funding(item, f"userFunding[{index}]") for index, item in enumerate(rows)]


def parse_rate_limit(raw: object) -> RateLimit:
    """Parse userRateLimit. How the cap is computed is VERIFY in the official docs."""
    entry = _object(raw, "userRateLimit")
    return RateLimit(
        cum_volume=_decimal(_required(entry, "cumVlm", "userRateLimit"), "userRateLimit.cumVlm"),
        requests_used=_whole(
            _required(entry, "nRequestsUsed", "userRateLimit"),
            "userRateLimit.nRequestsUsed",
            minimum=0,
        ),
        requests_cap=_whole(
            _required(entry, "nRequestsCap", "userRateLimit"),
            "userRateLimit.nRequestsCap",
            minimum=0,
        ),
        requests_surplus=_whole(
            _required(entry, "nRequestsSurplus", "userRateLimit"),
            "userRateLimit.nRequestsSurplus",
            minimum=0,
        ),
    )


def parse_extra_agents(raw: object) -> list[ExtraAgent]:
    """Parse extraAgents. This request type is not on the official info pages (VERIFY)."""
    rows = _list(raw, "extraAgents")
    return [_agent(item, f"extraAgents[{index}]") for index, item in enumerate(rows)]


def agent_seconds_left(agent: ExtraAgent, now: datetime) -> int:
    """Whole seconds from now until valid_until. Negative means already expired.

    now is supplied by the caller. This function does not read the clock.
    """
    if not isinstance(agent, ExtraAgent):
        raise ValidationFailed("extraAgents: expected an agent")
    moment = _utc(now, "now")
    return math.floor((agent.valid_until - moment).total_seconds())


def parse_user_fee_rates(raw: object) -> UserFeeRates:
    """Parse the account's current userFees rates. The schedule tables are ignored."""
    entry = _object(raw, "userFees")
    return UserFeeRates(
        taker=_decimal(_required(entry, "userCrossRate", "userFees"), "userFees.userCrossRate"),
        maker=_decimal(_required(entry, "userAddRate", "userFees"), "userFees.userAddRate"),
        spot_taker=_decimal(
            _required(entry, "userSpotCrossRate", "userFees"),
            "userFees.userSpotCrossRate",
        ),
        spot_maker=_decimal(
            _required(entry, "userSpotAddRate", "userFees"),
            "userFees.userSpotAddRate",
        ),
    )


def parse_sub_accounts(raw: object) -> list[object]:
    """Empty means there are no sub-accounts. Any other shape was never observed."""
    if raw is None or raw == []:
        return []
    raise ValidationFailed("sub-accounts are not supported yet")


def _token_balance(raw: object, path: str) -> TokenBalance:
    entry = _object(raw, path)
    return TokenBalance(
        coin=_text(_required(entry, "coin", path), f"{path}.coin"),
        token_index=_whole(_required(entry, "token", path), f"{path}.token", minimum=0),
        total=_decimal(_required(entry, "total", path), f"{path}.total"),
        hold=_decimal(_required(entry, "hold", path), f"{path}.hold"),
        entry_ntl=_decimal(_required(entry, "entryNtl", path), f"{path}.entryNtl"),
    )


def _available_after_maintenance(raw: object) -> tuple[tuple[int, Decimal], ...]:
    rows = _list(raw, "spotClearinghouseState.tokenToAvailableAfterMaintenance")
    found: list[tuple[int, Decimal]] = []
    seen: set[int] = set()
    for index, item in enumerate(rows):
        path = f"spotClearinghouseState.tokenToAvailableAfterMaintenance[{index}]"
        pair = _list(item, path)
        if len(pair) != 2:
            raise ValidationFailed(f"{path}: expected a token and an amount")
        token = _whole(pair[0], f"{path}[0]", minimum=0)
        if token in seen:
            raise ValidationFailed(f"{path}: repeated token")
        seen.add(token)
        found.append((token, _decimal(pair[1], f"{path}[1]")))
    return tuple(found)


def _margin_summary(raw: object, path: str) -> MarginSummary:
    entry = _object(raw, path)
    return MarginSummary(
        account_value=_decimal(_required(entry, "accountValue", path), f"{path}.accountValue"),
        total_ntl_pos=_decimal(_required(entry, "totalNtlPos", path), f"{path}.totalNtlPos"),
        total_raw_usd=_decimal(_required(entry, "totalRawUsd", path), f"{path}.totalRawUsd"),
        total_margin_used=_decimal(
            _required(entry, "totalMarginUsed", path),
            f"{path}.totalMarginUsed",
        ),
    )


def _perp_position(raw: object, path: str) -> PerpPosition | None:
    entry = _object(raw, path)
    entry_type = _required(entry, "type", path)
    if entry_type != "oneWay":
        raise ValidationFailed(f"{path}.type: entry type is not supported yet")
    position = _object(_required(entry, "position", path), f"{path}.position")
    prefix = f"{path}.position"
    szi = _decimal(_required(position, "szi", prefix), f"{prefix}.szi")
    leverage = _object(_required(position, "leverage", prefix), f"{prefix}.leverage")
    funding = _object(_required(position, "cumFunding", prefix), f"{prefix}.cumFunding")
    liquidation = _required(position, "liquidationPx", prefix)
    coin = _text(_required(position, "coin", prefix), f"{prefix}.coin")
    entry_price = _decimal(_required(position, "entryPx", prefix), f"{prefix}.entryPx")
    position_value = _decimal(
        _required(position, "positionValue", prefix),
        f"{prefix}.positionValue",
    )
    unrealized_pnl = _decimal(
        _required(position, "unrealizedPnl", prefix),
        f"{prefix}.unrealizedPnl",
    )
    return_on_equity = _decimal(
        _required(position, "returnOnEquity", prefix),
        f"{prefix}.returnOnEquity",
    )
    liquidation_price = (
        None if liquidation is None else _decimal(liquidation, f"{prefix}.liquidationPx")
    )
    margin_used = _decimal(_required(position, "marginUsed", prefix), f"{prefix}.marginUsed")
    max_leverage = _whole(
        _required(position, "maxLeverage", prefix),
        f"{prefix}.maxLeverage",
        minimum=1,
    )
    leverage_mode = _leverage_type(
        _required(leverage, "type", f"{prefix}.leverage"),
        f"{prefix}.leverage.type",
    )
    leverage_value = _whole(
        _required(leverage, "value", f"{prefix}.leverage"),
        f"{prefix}.leverage.value",
        minimum=1,
    )
    cum_funding_paid = CumFundingPaid(
        all_time=_decimal(
            _required(funding, "allTime", f"{prefix}.cumFunding"),
            f"{prefix}.cumFunding.allTime",
        ),
        since_open=_decimal(
            _required(funding, "sinceOpen", f"{prefix}.cumFunding"),
            f"{prefix}.cumFunding.sinceOpen",
        ),
        since_change=_decimal(
            _required(funding, "sinceChange", f"{prefix}.cumFunding"),
            f"{prefix}.cumFunding.sinceChange",
        ),
    )
    if szi == 0:
        return None
    return PerpPosition(
        coin=coin,
        szi=szi,
        side=PositionDirection.LONG if szi > 0 else PositionDirection.SHORT,
        size=abs(szi),
        entry_price=entry_price,
        position_value=position_value,
        unrealized_pnl=unrealized_pnl,
        return_on_equity=return_on_equity,
        liquidation_price=liquidation_price,
        margin_used=margin_used,
        max_leverage=max_leverage,
        leverage_mode=leverage_mode,
        leverage_value=leverage_value,
        cum_funding_paid=cum_funding_paid,
    )


def _leverage_type(value: object, path: str) -> LeverageType:
    if value == LeverageType.CROSS.value:
        return LeverageType.CROSS
    if value == LeverageType.ISOLATED.value:
        return LeverageType.ISOLATED
    raise ValidationFailed(f"{path}: leverage type is not supported yet")


def _venue_order(raw: object, path: str) -> VenueOrder:
    entry = _object(raw, path)
    coin = _text(_required(entry, "coin", path), f"{path}.coin")
    side = _book_side(_required(entry, "side", path), f"{path}.side")
    limit_price = _decimal(_required(entry, "limitPx", path), f"{path}.limitPx")
    remaining_size = _decimal(_required(entry, "sz", path), f"{path}.sz")
    original_size = _decimal(_required(entry, "origSz", path), f"{path}.origSz")
    oid = _whole(_required(entry, "oid", path), f"{path}.oid", minimum=0)
    timestamp = _millis(_required(entry, "timestamp", path), f"{path}.timestamp")
    order_type = _text(_required(entry, "orderType", path), f"{path}.orderType")
    tif = _text(_required(entry, "tif", path), f"{path}.tif")
    is_trigger = _boolean(_required(entry, "isTrigger", path), f"{path}.isTrigger")
    trigger_px = _decimal(_required(entry, "triggerPx", path), f"{path}.triggerPx")
    trigger_condition = _text(
        _required(entry, "triggerCondition", path),
        f"{path}.triggerCondition",
    )
    reduce_only = _boolean(_required(entry, "reduceOnly", path), f"{path}.reduceOnly")
    cloid = _cloid(_required(entry, "cloid", path), f"{path}.cloid")
    is_position_tpsl = _boolean(
        _required(entry, "isPositionTpsl", path),
        f"{path}.isPositionTpsl",
    )
    _non_negative_decimal(limit_price, f"{path}.limitPx")
    _non_negative_decimal(trigger_px, f"{path}.triggerPx")
    _non_negative_decimal(remaining_size, f"{path}.sz")
    _non_negative_decimal(original_size, f"{path}.origSz")
    if remaining_size > original_size:
        raise ValidationFailed(f"{path}.sz: remaining size is above the original size")
    children_raw = _list(_required(entry, "children", path), f"{path}.children")
    children = tuple(
        _venue_order(child, f"{path}.children[{index}]")
        for index, child in enumerate(children_raw)
    )
    return VenueOrder(
        coin=coin,
        side=side,
        limit_price=limit_price,
        remaining_size=remaining_size,
        original_size=original_size,
        oid=oid,
        timestamp=timestamp,
        order_type=order_type,
        tif=tif,
        is_trigger=is_trigger,
        trigger_px=trigger_px,
        trigger_condition=trigger_condition,
        reduce_only=reduce_only,
        cloid=cloid,
        is_position_tpsl=is_position_tpsl,
        children=children,
    )


def _book_side(value: object, path: str) -> BookSide:
    if value == "B":
        return BookSide.BUY
    if value == "A":
        return BookSide.SELL
    raise ValidationFailed(f"{path}: expected side B or A")


def _cloid(value: object, path: str) -> str | None:
    if value is None:
        return None
    if isinstance(value, str) and value != "":
        return value
    raise ValidationFailed(f"{path}: expected text or null")


def _order_state(value: object, order: VenueOrder, path: str) -> tuple[VenueOrderState, str]:
    if not isinstance(value, str):
        raise ValidationFailed(f"{path}: expected text")
    if value == "open":
        if order.remaining_size == 0:
            raise ValidationFailed(f"{path}: open order has no remaining size")
        if order.remaining_size < order.original_size:
            return VenueOrderState.PARTIALLY_FILLED, value
        return VenueOrderState.OPEN, value
    if value == "filled":
        # A filled row that still has size left contradicts itself. Leave it unresolved.
        if order.remaining_size > 0:
            return VenueOrderState.OTHER, value
        return VenueOrderState.FILLED, value
    if value == "canceled" or value == "scheduledCancel" or value.endswith("Canceled"):
        return VenueOrderState.CANCELED, value
    if value == "rejected" or value.endswith("Rejected"):
        return VenueOrderState.REJECTED, value
    return VenueOrderState.OTHER, value


def _filled_size(order: VenueOrder) -> Decimal:
    return order.original_size - order.remaining_size


def _status_result(
    raw_status: object,
    order: VenueOrder,
    path: str,
    status_time: datetime,
) -> OrderStatusResult:
    state, exact = _order_state(raw_status, order, path)
    return OrderStatusResult(
        state=state,
        raw_status=exact,
        order=order,
        status_time=status_time,
        filled_size=_filled_size(order),
    )


def _historical_row(raw: object, path: str) -> OrderStatusResult:
    entry = _object(raw, path)
    order = _venue_order(_required(entry, "order", path), f"{path}.order")
    return _status_result(
        _required(entry, "status", path),
        order,
        f"{path}.status",
        _millis(_required(entry, "statusTimestamp", path), f"{path}.statusTimestamp"),
    )


def _winning_row(group: list[OrderStatusResult]) -> OrderStatusResult:
    settled = [row for row in group if row.state not in _LIVE_STATES]
    pool = settled if settled else group
    latest = max(row.status_time for row in pool if row.status_time is not None)
    winners = [row for row in pool if row.status_time == latest]
    states = {row.state for row in winners}
    if len(states) > 1 and settled:
        raise ValidationFailed(
            "historicalOrders: two terminal statuses for one order share a timestamp"
        )
    first = winners[0]
    for other in winners[1:]:
        if not _same_status(first, other):
            raise ValidationFailed(
                "historicalOrders: one order has conflicting rows at the same timestamp"
            )
    return first


def _same_status(left: OrderStatusResult, right: OrderStatusResult) -> bool:
    return (
        left.state is right.state
        and left.raw_status == right.raw_status
        and left.order == right.order
        and left.filled_size == right.filled_size
    )


def _newest_key(row: OrderStatusResult) -> tuple[datetime, int]:
    if row.status_time is None or row.order is None:
        raise ValidationFailed("historicalOrders: winning row is incomplete")
    return (row.status_time, row.order.oid)


def _fill(raw: object, path: str) -> Fill:
    entry = _object(raw, path)
    twap = _required(entry, "twapId", path)
    return Fill(
        coin=_text(_required(entry, "coin", path), f"{path}.coin"),
        px=_decimal(_required(entry, "px", path), f"{path}.px"),
        sz=_decimal(_required(entry, "sz", path), f"{path}.sz"),
        side=_book_side(_required(entry, "side", path), f"{path}.side"),
        time=_millis(_required(entry, "time", path), f"{path}.time"),
        start_position=_decimal(_required(entry, "startPosition", path), f"{path}.startPosition"),
        direction=_text(_required(entry, "dir", path), f"{path}.dir"),
        closed_pnl=_decimal(_required(entry, "closedPnl", path), f"{path}.closedPnl"),
        hash=_text(_required(entry, "hash", path), f"{path}.hash"),
        oid=_whole(_required(entry, "oid", path), f"{path}.oid", minimum=0),
        is_taker=_boolean(_required(entry, "crossed", path), f"{path}.crossed"),
        fee=_decimal(_required(entry, "fee", path), f"{path}.fee"),
        fee_token=_text(_required(entry, "feeToken", path), f"{path}.feeToken"),
        tid=_whole(_required(entry, "tid", path), f"{path}.tid", minimum=0),
        twap_id=None if twap is None else _whole(twap, f"{path}.twapId", minimum=0),
        cloid=_fill_cloid(entry.get("cloid")),
    )


def _fill_cloid(value: object) -> str | None:
    if isinstance(value, str) and value != "":
        return value
    return None


def _funding(raw: object, path: str) -> FundingPayment:
    entry = _object(raw, path)
    delta = _object(_required(entry, "delta", path), f"{path}.delta")
    if _required(delta, "type", f"{path}.delta") != "funding":
        raise ValidationFailed(f"{path}.delta.type: expected funding")
    samples = _required(delta, "nSamples", f"{path}.delta")
    return FundingPayment(
        time=_millis(_required(entry, "time", path), f"{path}.time"),
        hash=_text(_required(entry, "hash", path), f"{path}.hash"),
        coin=_text(_required(delta, "coin", f"{path}.delta"), f"{path}.delta.coin"),
        amount_received=_decimal(_required(delta, "usdc", f"{path}.delta"), f"{path}.delta.usdc"),
        szi=_decimal(_required(delta, "szi", f"{path}.delta"), f"{path}.delta.szi"),
        funding_rate=_decimal(
            _required(delta, "fundingRate", f"{path}.delta"),
            f"{path}.delta.fundingRate",
        ),
        n_samples=None if samples is None else _whole(samples, f"{path}.delta.nSamples", minimum=0),
    )


def _agent(raw: object, path: str) -> ExtraAgent:
    entry = _object(raw, path)
    address = _text(_required(entry, "address", path), f"{path}.address")
    return ExtraAgent(
        name=_text(_required(entry, "name", path), f"{path}.name"),
        address=address.lower(),
        valid_until=_millis(_required(entry, "validUntil", path), f"{path}.validUntil"),
    )


def _object(value: object, path: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValidationFailed(f"{path}: expected an object")
    return value


def _list(value: object, path: str) -> list[object]:
    if not isinstance(value, list):
        raise ValidationFailed(f"{path}: expected a list")
    return value


def _required(entry: dict[str, object], key: str, path: str) -> object:
    if key not in entry:
        raise ValidationFailed(f"{path}.{key}: missing")
    return entry[key]


def _text(value: object, path: str) -> str:
    if not isinstance(value, str) or value == "":
        raise ValidationFailed(f"{path}: expected text")
    return value


def _decimal(value: object, path: str) -> Decimal:
    if not isinstance(value, str):
        raise ValidationFailed(f"{path}: expected a decimal string")
    try:
        number = parse_decimal(value)
    except (TypeError, ValueError):
        raise ValidationFailed(f"{path}: expected a decimal string") from None
    if not number.is_finite():
        raise ValidationFailed(f"{path}: expected a decimal string")
    return number


def _non_negative_decimal(number: Decimal, path: str) -> None:
    if number < 0:
        raise ValidationFailed(f"{path}: expected a non-negative decimal")


def _whole(value: object, path: str, *, minimum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationFailed(f"{path}: expected an integer")
    if minimum is not None and value < minimum:
        raise ValidationFailed(f"{path}: expected an integer of at least {minimum}")
    return value


def _boolean(value: object, path: str) -> bool:
    if not isinstance(value, bool):
        raise ValidationFailed(f"{path}: expected a boolean")
    return value


def _millis(value: object, path: str) -> datetime:
    millis = _whole(value, path)
    if millis < 0:
        raise ValidationFailed(f"{path}: expected a millisecond timestamp")
    try:
        return datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=millis)
    except OverflowError:
        raise ValidationFailed(f"{path}: expected a millisecond timestamp") from None


def _utc(value: object, path: str) -> datetime:
    if not isinstance(value, datetime):
        raise ValidationFailed(f"{path}: expected a UTC timestamp")
    if value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise ValidationFailed(f"{path}: expected a UTC timestamp")
    return value.astimezone(UTC)
