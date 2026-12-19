from datetime import UTC, datetime, timedelta
from typing import Annotated

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator, model_validator

from pluri_api.domain.enums import (
    CancelOutcome,
    MarginMode,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionSide,
    TimeInForce,
)
from pluri_api.domain.money import DecimalValue, NonNegativeDecimal, PositiveDecimal


def _plain_int(value: object) -> object:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("a whole number is required")
    return value


def _utc_timestamp(value: datetime) -> datetime:
    if not isinstance(value, datetime):
        raise ValueError("timestamp must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware UTC")
    if value.utcoffset() != timedelta(0):
        raise ValueError("timestamp must be timezone-aware UTC")
    return value.astimezone(UTC)


Text = Annotated[str, Field(min_length=1, max_length=128)]
ShortId = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")]
PositiveInt = Annotated[int, BeforeValidator(_plain_int), Field(gt=0)]


class DomainModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Instrument(DomainModel):
    canonical_symbol: Text
    exchange_code: Text
    venue_symbol: Text
    tick_size: PositiveDecimal
    lot_size: PositiveDecimal
    min_notional: NonNegativeDecimal
    max_leverage: PositiveInt
    contract_multiplier: PositiveDecimal
    margin_asset: Text
    api_tradable: bool


class Balance(DomainModel):
    account_ref: Text
    asset: Text
    equity: DecimalValue
    # Available margin may be negative when the account is in deficit.
    # None means the venue does not report it reliably; callers needing it must
    # handle None explicitly, never treat it as zero.
    available_margin: DecimalValue | None = None
    used_margin: NonNegativeDecimal


class Position(DomainModel):
    instrument: Instrument
    side: PositionSide
    size: PositiveDecimal
    entry_price: PositiveDecimal
    mark_price: PositiveDecimal
    leverage: PositiveInt
    margin_mode: MarginMode
    liquidation_price: PositiveDecimal | None = None
    unrealized_pnl: DecimalValue


class LeverageSetting(DomainModel):
    """Live leverage and margin mode for one instrument. Read from the venue."""

    leverage: PositiveInt
    margin_mode: MarginMode


class OrderIntent(DomainModel):
    client_order_id: ShortId
    instrument: Instrument
    order_side: OrderSide
    order_type: OrderType
    quantity: PositiveDecimal
    limit_price: PositiveDecimal | None = None
    time_in_force: TimeInForce
    reduce_only: bool
    leverage: PositiveInt | None = None
    take_profit: PositiveDecimal | None = None
    stop_loss: PositiveDecimal | None = None
    # Basis points of protective slippage. 1000 is 10 percent. Market orders only.
    max_slippage_bps: PositiveInt | None = None

    @model_validator(mode="after")
    def limit_price_matches_order_type(self) -> "OrderIntent":
        if self.order_type is OrderType.LIMIT and self.limit_price is None:
            raise ValueError("a LIMIT order requires limit_price")
        if self.order_type is OrderType.MARKET and self.limit_price is not None:
            raise ValueError("a MARKET order must not have limit_price")
        if self.order_type is OrderType.MARKET and self.time_in_force is TimeInForce.ALO:
            raise ValueError("a MARKET order cannot use ALO")
        if self.max_slippage_bps is not None and self.order_type is not OrderType.MARKET:
            raise ValueError("max_slippage_bps is only allowed on a MARKET order")
        if self.max_slippage_bps is not None and self.max_slippage_bps > 1000:
            raise ValueError("max_slippage_bps cannot exceed 1000")
        return self


class ExchangeOrder(DomainModel):
    exchange_order_id: Text | None = None
    # None when the venue order was not placed by Pluri and has no client id.
    client_order_id: ShortId | None = None
    instrument_symbol: Text
    order_side: OrderSide
    order_type: OrderType
    reduce_only: bool
    limit_price: PositiveDecimal | None = None
    # None when the venue did not report a time in force.
    time_in_force: TimeInForce | None = None
    created_at: datetime | None = None
    status: OrderStatus
    quantity: PositiveDecimal
    filled_quantity: NonNegativeDecimal
    average_price: PositiveDecimal | None = None
    raw_status: Annotated[str, Field(max_length=128)]

    @field_validator("created_at")
    @classmethod
    def created_at_is_utc(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        return _utc_timestamp(value)

    @model_validator(mode="after")
    def filled_quantity_matches_status(self) -> "ExchangeOrder":
        if self.filled_quantity > self.quantity:
            raise ValueError("filled_quantity cannot exceed quantity")
        if self.status is OrderStatus.FILLED and self.filled_quantity != self.quantity:
            raise ValueError("FILLED requires filled_quantity equal to quantity")
        return self


class CancelAllItem(DomainModel):
    """One open order and what cancel_all did with it."""

    exchange_order_id: str
    client_order_id: str | None = None
    instrument: Instrument
    outcome: CancelOutcome
    conclusive_after_ms: int | None = None
    # Fixed Pluri text, or an exchange text the adapter has already redacted.
    reason: str | None = None

    @field_validator("conclusive_after_ms", mode="before")
    @classmethod
    def conclusive_after_ms_is_plain_int(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("conclusive_after_ms must be a non-negative whole number")
        return value

    @field_validator("reason")
    @classmethod
    def reason_is_not_empty(cls, value: str | None) -> str | None:
        if value == "":
            raise ValueError("reason may not be an empty string")
        return value

    @model_validator(mode="after")
    def conclusive_time_only_when_unknown(self) -> "CancelAllItem":
        if self.conclusive_after_ms is not None and self.outcome is not CancelOutcome.UNKNOWN:
            raise ValueError("conclusive_after_ms may be set only when outcome is UNKNOWN")
        return self


class CancelAllResult(DomainModel):
    """Per-order result of cancel_all. local_unresolved means the picture may be incomplete."""

    items: list[CancelAllItem]
    local_unresolved: bool
    # Open orders that were in scope but are not supported by this adapter.
    # They were not cancelled.
    skipped_unsupported_orders: int = 0

    @field_validator("skipped_unsupported_orders", mode="before")
    @classmethod
    def skipped_unsupported_orders_is_plain_int(cls, value: object) -> object:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("skipped_unsupported_orders must be a non-negative whole number")
        return value

    def still_open(self) -> list[CancelAllItem]:
        """Items whose outcome is not CANCELLED."""
        return [item for item in self.items if item.outcome is not CancelOutcome.CANCELLED]


class Fill(DomainModel):
    exchange_trade_id: ShortId
    # The venue's own order id, so a fill can be matched without a client id.
    exchange_order_id: Text
    # None when the fill's order was not placed by Pluri and has no client id.
    client_order_id: ShortId | None = None
    instrument_symbol: Text
    order_side: OrderSide
    price: PositiveDecimal
    quantity: PositiveDecimal
    # Fee may be negative when the venue pays a maker rebate.
    fee: DecimalValue
    fee_asset: Text
    is_maker: bool
    timestamp: datetime

    @field_validator("timestamp")
    @classmethod
    def timestamp_is_utc(cls, value: datetime) -> datetime:
        return _utc_timestamp(value)


class FundingPayment(DomainModel):
    """One funding payment. Amount is decimal and may be negative when the account pays."""

    instrument_symbol: Text
    timestamp: datetime
    amount: DecimalValue
    rate: DecimalValue | None = None

    @field_validator("timestamp")
    @classmethod
    def timestamp_is_utc(cls, value: datetime) -> datetime:
        return _utc_timestamp(value)
