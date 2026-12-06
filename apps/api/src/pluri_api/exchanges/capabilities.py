from pydantic import model_validator

from pluri_api.domain.enums import (
    MarginMode,
    MarketOrderStyle,
    OrderType,
    PositionMode,
    TimeInForce,
    TpSlStyle,
)
from pluri_api.domain.models import DomainModel, PositiveInt, Text


class ExchangeCapabilities(DomainModel):
    """What one venue can do. This is a contract, not a live query."""

    exchange_code: Text
    supported_order_types: set[OrderType]
    supported_time_in_force: set[TimeInForce]
    supports_reduce_only: bool
    supports_post_only: bool
    tp_sl_style: TpSlStyle
    position_modes: set[PositionMode]
    margin_modes: set[MarginMode]
    supports_leverage_per_side: bool
    supports_client_order_id: bool
    supports_order_lookup_by_client_id: bool
    max_orders_per_batch: PositiveInt
    has_testnet: bool
    market_order_style: MarketOrderStyle
    enforce_price_tick_in_engine: bool
    notes: Text

    @model_validator(mode="after")
    def lookup_requires_client_order_id(self) -> "ExchangeCapabilities":
        if self.supports_order_lookup_by_client_id and not self.supports_client_order_id:
            raise ValueError("order lookup by client id requires client order id support")
        return self
