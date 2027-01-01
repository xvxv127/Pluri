"""Inbound preview body. Extra fields are refused. Errors never echo input."""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from pluri_api.domain.enums import OrderSide, OrderType, TimeInForce
from pluri_api.orders.plan import OrderRequestDraft, default_slippage_bps

_SYMBOL = re.compile(r"^[A-Za-z0-9-]{1,32}$")
_PLAIN_DECIMAL = re.compile(r"^[0-9]+(\.[0-9]+)?$")
_MAX_NOTIONAL = Decimal("1000000")
_MAX_LIMIT_PRICE = Decimal("1000000000")


class PreviewRequest(BaseModel):
    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        hide_input_in_errors=True,
    )

    exchange_code: Literal["hyperliquid"]
    environment: Literal["testnet"]
    symbol: str = Field(min_length=1, max_length=32)
    side: OrderSide
    order_type: OrderType
    notional_usd: Decimal
    limit_price: Decimal | None = None
    time_in_force: TimeInForce | None = None
    max_slippage_bps: int | None = None
    account_ids: list[UUID] = Field(min_length=1, max_length=20)

    @field_validator("symbol")
    @classmethod
    def symbol_shape(cls, value: str) -> str:
        if _SYMBOL.fullmatch(value) is None:
            raise ValueError("symbol is invalid")
        return value

    @field_validator("notional_usd", mode="before")
    @classmethod
    def notional_is_decimal_string(cls, value: object) -> Decimal:
        number = _decimal_string(value)
        if number <= 0 or number > _MAX_NOTIONAL:
            raise ValueError("notional is invalid")
        if _decimal_places(number) > 2:
            raise ValueError("notional is invalid")
        return number

    @field_validator("limit_price", mode="before")
    @classmethod
    def limit_is_decimal_string(cls, value: object) -> Decimal | None:
        if value is None:
            return None
        number = _decimal_string(value)
        if number <= 0 or number > _MAX_LIMIT_PRICE:
            raise ValueError("limit price is invalid")
        if _decimal_places(number) > 10:
            raise ValueError("limit price is invalid")
        return number

    @field_validator("max_slippage_bps")
    @classmethod
    def slippage_range(cls, value: int | None) -> int | None:
        if value is None:
            return None
        if isinstance(value, bool) or value < 1 or value > 1000:
            raise ValueError("slippage is invalid")
        return value

    @model_validator(mode="after")
    def order_shape(self) -> PreviewRequest:
        time_in_force = self.time_in_force
        if time_in_force is None:
            time_in_force = (
                TimeInForce.IOC if self.order_type is OrderType.MARKET else TimeInForce.GTC
            )
        if self.order_type is OrderType.LIMIT and self.limit_price is None:
            raise ValueError("a LIMIT order requires limit_price")
        if self.order_type is OrderType.MARKET and self.limit_price is not None:
            raise ValueError("a MARKET order must not have limit_price")
        if self.order_type is OrderType.MARKET and time_in_force is TimeInForce.ALO:
            raise ValueError("a MARKET order cannot use ALO")
        if self.max_slippage_bps is not None and self.order_type is not OrderType.MARKET:
            raise ValueError("max_slippage_bps is only allowed on a MARKET order")
        return self

    def to_draft(self) -> OrderRequestDraft:
        time_in_force = self.time_in_force
        if time_in_force is None:
            time_in_force = (
                TimeInForce.IOC if self.order_type is OrderType.MARKET else TimeInForce.GTC
            )
        return OrderRequestDraft(
            symbol=self.symbol,
            side=self.side,
            order_type=self.order_type,
            notional_usd=self.notional_usd,
            limit_price=self.limit_price,
            time_in_force=time_in_force,
            max_slippage_bps=default_slippage_bps(self.order_type, self.max_slippage_bps),
            account_ids=tuple(self.account_ids),
            exchange_code=self.exchange_code,
            environment=self.environment,
        )


class SubmitRequest(PreviewRequest):
    request_id: UUID


def _decimal_string(value: object) -> Decimal:
    if not isinstance(value, str) or _PLAIN_DECIMAL.fullmatch(value) is None:
        raise ValueError("decimal string required")
    try:
        number = Decimal(value)
    except Exception as exc:
        raise ValueError("decimal string required") from exc
    if not number.is_finite():
        raise ValueError("decimal string required")
    return number


def _decimal_places(value: Decimal) -> int:
    exponent = value.as_tuple().exponent
    if not isinstance(exponent, int):
        return 99
    if exponent >= 0:
        return 0
    return -exponent
