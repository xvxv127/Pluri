from datetime import date
from typing import Annotated

from pydantic import Field, computed_field, model_validator

from pluri_api.domain.enums import (
    CredentialStyle,
    MarginMode,
    MarketOrderStyle,
    OrderType,
    PositionMode,
    TimeInForce,
    TpSlStyle,
)
from pluri_api.domain.models import DomainModel, PositiveInt

_ExchangeCode = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{1,31}$")]
_Notes = Annotated[str, Field(max_length=500)]


class ExchangeCapabilities(DomainModel):
    """What one venue can do. This is a contract, not a live query."""

    exchange_code: _ExchangeCode
    supported_order_types: frozenset[OrderType] = Field(min_length=1)
    supported_time_in_force: frozenset[TimeInForce] = Field(min_length=1)
    supports_reduce_only: bool
    supports_post_only: bool
    tp_sl_style: TpSlStyle
    position_modes: frozenset[PositionMode] = Field(min_length=1)
    margin_modes: frozenset[MarginMode] = Field(min_length=1)
    supports_leverage_per_side: bool
    supports_client_order_id: bool
    supports_order_lookup_by_client_id: bool
    supports_cancel_all: bool = False
    supports_set_leverage: bool = False
    supports_tp_sl: bool = False
    supports_private_stream: bool = False
    supports_close_position: bool = False
    max_orders_per_batch: PositiveInt
    has_testnet: bool
    market_order_style: MarketOrderStyle
    enforce_price_tick_in_engine: bool
    credential_style: CredentialStyle
    withdrawal_permission_detectable: bool
    requires_kyc_for_trading: bool
    read_only: bool = False
    max_open_orders_per_account: PositiveInt | None = None
    matrix_reviewed_on: date
    notes: _Notes | None = None

    @computed_field
    @property
    def can_close_positions(self) -> bool:
        """Whether this venue may be used to close a position.

        True only when close_position is declared, reduce-only orders are
        supported, and the adapter is not read-only. Reduce-only support alone
        does not mean the adapter implements close_position.
        """
        return (
            self.supports_close_position
            and self.supports_reduce_only
            and not self.read_only
        )

    @model_validator(mode="after")
    def lookup_requires_client_order_id(self) -> "ExchangeCapabilities":
        if self.supports_order_lookup_by_client_id and not self.supports_client_order_id:
            raise ValueError("order lookup by client id requires client order id support")
        return self

    @model_validator(mode="after")
    def read_only_supports_no_trading_operations(self) -> "ExchangeCapabilities":
        if not self.read_only:
            return self
        if (
            self.supports_cancel_all
            or self.supports_set_leverage
            or self.supports_tp_sl
            or self.supports_private_stream
            or self.supports_close_position
        ):
            raise ValueError("a read-only adapter cannot support trading operations")
        return self

    @model_validator(mode="after")
    def close_position_requires_reduce_only_and_writes(self) -> "ExchangeCapabilities":
        if not self.supports_close_position:
            return self
        if not self.supports_reduce_only:
            raise ValueError("supports_close_position requires supports_reduce_only")
        if self.read_only:
            raise ValueError("supports_close_position requires a writable adapter")
        return self

    @model_validator(mode="after")
    def slippage_style_requires_limit_orders(self) -> "ExchangeCapabilities":
        if self.market_order_style is MarketOrderStyle.IOC_LIMIT_WITH_SLIPPAGE:
            if OrderType.LIMIT not in self.supported_order_types:
                raise ValueError("IOC limit with slippage requires LIMIT in supported_order_types")
        return self

    @model_validator(mode="after")
    def post_only_matches_alo(self) -> "ExchangeCapabilities":
        has_alo = TimeInForce.ALO in self.supported_time_in_force
        if self.supports_post_only is not has_alo:
            raise ValueError("supports_post_only must be true exactly when ALO is supported")
        return self

    @model_validator(mode="after")
    def leverage_per_side_needs_hedge(self) -> "ExchangeCapabilities":
        if self.supports_leverage_per_side and PositionMode.HEDGE not in self.position_modes:
            raise ValueError("leverage per side requires HEDGE in position_modes")
        return self

    @model_validator(mode="after")
    def review_date_is_not_in_the_future(self) -> "ExchangeCapabilities":
        if self.matrix_reviewed_on > date.today():
            raise ValueError("matrix_reviewed_on must not be in the future")
        return self
