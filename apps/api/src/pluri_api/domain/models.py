from datetime import UTC, datetime, timedelta
from typing import Annotated

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator, model_validator

from pluri_api.domain.enums import MarginMode, OrderSide, OrderType, PositionSide, TimeInForce
from pluri_api.domain.money import DecimalValue, NonNegativeDecimal, PositiveDecimal


def _plain_int(value: object) -> object:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("a whole number is required")
    return value


def _utc_timestamp(value: datetime) -> datetime:
    if not isinstance(value, datetime):
        raise ValueError("timestamp must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware UTC")
    if value.utcoffset() != timedelta(0):
        raise ValueError("timestamp must be timezone-aware UTC")
    return value.astimezone(UTC)


Text = Annotated[str, Field(min_length=1)]
PositiveInt = Annotated[int, BeforeValidator(_plain_int), Field(gt=0)]


class DomainModel(BaseModel):
    model_config = ConfigDict(frozen=True)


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
    available_margin: NonNegativeDecimal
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


class OrderIntent(DomainModel):
    client_order_id: Text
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

    @model_validator(mode="after")
    def limit_price_matches_order_type(self) -> "OrderIntent":
        if self.order_type is OrderType.LIMIT and self.limit_price is None:
            raise ValueError("a LIMIT order requires limit_price")
        if self.order_type is OrderType.MARKET and self.limit_price is not None:
            raise ValueError("a MARKET order must not have limit_price")
        return self


class ExchangeOrder(DomainModel):
    exchange_order_id: Text | None = None
    client_order_id: Text
    status: Text
    filled_quantity: NonNegativeDecimal
    average_price: PositiveDecimal | None = None
    raw_status: str


class Fill(DomainModel):
    exchange_trade_id: Text
    client_order_id: Text
    price: PositiveDecimal
    quantity: PositiveDecimal
    fee: NonNegativeDecimal
    fee_asset: Text
    is_maker: bool
    timestamp: datetime

    @field_validator("timestamp")
    @classmethod
    def timestamp_is_utc(cls, value: datetime) -> datetime:
        return _utc_timestamp(value)
