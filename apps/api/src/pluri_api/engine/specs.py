"""Stored order spec for one leg. The client order id is never stored."""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from pydantic import model_validator

from pluri_api.domain.enums import OrderSide, OrderType, TimeInForce
from pluri_api.domain.models import (
    DomainModel,
    Instrument,
    OrderIntent,
    PositiveInt,
)
from pluri_api.domain.money import PositiveDecimal
from pluri_api.engine.models import Leg
from pluri_api.engine.records import _reject_floats

PLACEHOLDER_CLIENT_ORDER_ID = "placeholder"


class OrderSpec(DomainModel):
    """The order to send for one leg. Same fields as OrderIntent except client_order_id."""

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
    max_slippage_bps: PositiveInt | None = None

    @model_validator(mode="after")
    def limit_price_matches_order_type(self) -> "OrderSpec":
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

    @classmethod
    def from_intent(cls, intent: OrderIntent) -> "OrderSpec":
        payload = intent.model_dump()
        payload.pop("client_order_id")
        return cls.model_validate(payload)

    def to_intent(self, client_order_id: str) -> OrderIntent:
        payload = self.model_dump()
        payload["client_order_id"] = client_order_id
        return OrderIntent.model_validate(payload)


def spec_to_payload(spec: OrderSpec) -> dict[str, Any]:
    """JSON-safe spec body. Decimals are strings. client_order_id is never included."""
    payload = spec.model_dump(mode="json")
    if "client_order_id" in payload:
        raise ValueError("spec payload must not contain client_order_id")
    _reject_floats(payload)
    return payload


def spec_from_payload(payload: dict[str, Any]) -> OrderSpec:
    """Rebuild a spec. Unknown keys and client_order_id are rejected."""
    if not isinstance(payload, dict):
        raise ValueError("spec payload must be a dict")
    if "client_order_id" in payload:
        raise ValueError("spec payload must not contain client_order_id")
    _reject_floats(payload)
    return OrderSpec.model_validate(payload)


def require_specs(leg_ids: set[UUID], specs: Mapping[UUID, OrderSpec]) -> None:
    """Exactly one spec per call leg. Missing or extra keys are refused."""
    if set(specs) != leg_ids:
        raise ValueError("exactly one spec per leg is required")


def require_matching_specs(
    legs: tuple[Leg, ...], specs: Mapping[UUID, OrderSpec]
) -> None:
    """Exactly one spec per leg, and each spec agrees with its leg."""
    require_specs({leg.leg_id for leg in legs}, specs)
    for leg in legs:
        spec = specs[leg.leg_id]
        if spec.quantity != leg.quantity:
            raise ValueError("spec quantity must match the leg")
        if spec.instrument.exchange_code != leg.exchange_code:
            raise ValueError("spec exchange_code must match the leg")
