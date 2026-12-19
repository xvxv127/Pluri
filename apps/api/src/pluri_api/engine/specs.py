"""Stored specs for one leg. The client order id is never stored."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from pydantic import model_validator

from pluri_api.domain.enums import (
    MarginMode,
    OrderSide,
    OrderType,
    PositionSide,
    RequestType,
    TimeInForce,
)
from pluri_api.domain.models import (
    DomainModel,
    Instrument,
    OrderIntent,
    PositiveInt,
    ShortId,
    Text,
)
from pluri_api.domain.money import PositiveDecimal
from pluri_api.engine.models import Leg
from pluri_api.engine.records import _reject_floats

PLACEHOLDER_CLIENT_ORDER_ID = "placeholder"
# Cancel, cancel-all and leverage legs store quantity 1. It is a unit, not a size.
UNIT_QUANTITY = Decimal("1")


class OrderSpec(DomainModel):
    """The order to send for one leg. Same fields as OrderIntent except client_order_id."""

    spec_type: Literal["ORDER"] = "ORDER"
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
    # Close specs store the snapshotted position side. OPEN specs leave this unset.
    position_side: PositionSide | None = None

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
        payload.pop("spec_type", None)
        payload.pop("position_side", None)
        payload["client_order_id"] = client_order_id
        return OrderIntent.model_validate(payload)


class CancelSpec(DomainModel):
    """Cancel one existing order. target_order_ref is that order's client id."""

    spec_type: Literal["CANCEL"] = "CANCEL"
    instrument: Instrument
    target_order_ref: ShortId


class CancelAllSpec(DomainModel):
    """Cancel open orders. instrument None means every perpetual on the account."""

    spec_type: Literal["CANCEL_ALL"] = "CANCEL_ALL"
    exchange_code: Text
    instrument: Instrument | None = None

    @model_validator(mode="after")
    def instrument_matches_exchange(self) -> "CancelAllSpec":
        instrument = self.instrument
        if instrument is not None and instrument.exchange_code != self.exchange_code:
            raise ValueError("instrument exchange_code must match the spec")
        return self


class SetLeverageSpec(DomainModel):
    """Set leverage and margin mode for one instrument. No order is placed."""

    spec_type: Literal["SET_LEVERAGE"] = "SET_LEVERAGE"
    instrument: Instrument
    leverage: PositiveInt
    margin_mode: MarginMode


LegSpec = OrderSpec | CancelSpec | CancelAllSpec | SetLeverageSpec

_SPEC_TYPES: dict[str, type[LegSpec]] = {
    "ORDER": OrderSpec,
    "CANCEL": CancelSpec,
    "CANCEL_ALL": CancelAllSpec,
    "SET_LEVERAGE": SetLeverageSpec,
}


def spec_quantity(spec: LegSpec) -> Decimal:
    """The leg quantity this spec implies. Non-order specs use the unit 1."""
    if isinstance(spec, OrderSpec):
        return spec.quantity
    return UNIT_QUANTITY


def spec_exchange_code(spec: LegSpec) -> str:
    instrument = getattr(spec, "instrument", None)
    if instrument is not None:
        return instrument.exchange_code
    if isinstance(spec, CancelAllSpec):
        return spec.exchange_code
    raise ValueError("spec is missing an exchange_code")


def spec_to_payload(spec: LegSpec) -> dict[str, Any]:
    """JSON-safe spec body. Decimals are strings. client_order_id is never included."""
    payload = spec.model_dump(mode="json")
    if "client_order_id" in payload:
        raise ValueError("spec payload must not contain client_order_id")
    _reject_floats(payload)
    return payload


def spec_from_payload(payload: dict[str, Any]) -> OrderSpec:
    """Rebuild an order spec. Unknown keys and client_order_id are rejected."""
    spec = leg_spec_from_payload(payload)
    if not isinstance(spec, OrderSpec):
        raise ValueError("spec payload is not an order spec")
    return spec


def leg_spec_from_payload(payload: dict[str, Any]) -> LegSpec:
    """Rebuild any stored spec. A missing spec_type is an old order spec."""
    if not isinstance(payload, dict):
        raise ValueError("spec payload must be a dict")
    if "client_order_id" in payload:
        raise ValueError("spec payload must not contain client_order_id")
    _reject_floats(payload)
    spec_type = payload.get("spec_type", "ORDER")
    if not isinstance(spec_type, str) or spec_type not in _SPEC_TYPES:
        raise ValueError("spec_type is not recognised")
    return _SPEC_TYPES[spec_type].model_validate(payload)


def require_specs(leg_ids: set[UUID], specs: Mapping[UUID, LegSpec]) -> None:
    """Exactly one spec per call leg. Missing or extra keys are refused."""
    if set(specs) != leg_ids:
        raise ValueError("exactly one spec per leg is required")


def require_matching_specs(
    legs: tuple[Leg, ...], specs: Mapping[UUID, LegSpec]
) -> None:
    """Exactly one spec per leg, and each spec agrees with its leg."""
    require_specs({leg.leg_id for leg in legs}, specs)
    for leg in legs:
        spec = specs[leg.leg_id]
        if spec_quantity(spec) != leg.quantity:
            raise ValueError("spec quantity must match the leg")
        if spec_exchange_code(spec) != leg.exchange_code:
            raise ValueError("spec exchange_code must match the leg")


def require_kind_specs(
    kind: RequestType, legs: tuple[Leg, ...], specs: Mapping[UUID, LegSpec]
) -> None:
    """Each action kind accepts only its own spec shape."""
    require_matching_specs(legs, specs)
    for leg in legs:
        spec = specs[leg.leg_id]
        if kind in {RequestType.OPEN, RequestType.CLOSE}:
            if not isinstance(spec, OrderSpec):
                raise ValueError("this action kind requires an order spec")
            if kind is RequestType.CLOSE:
                if not spec.reduce_only:
                    raise ValueError("a CLOSE spec must be reduce_only")
                if spec.order_type is not OrderType.MARKET:
                    raise ValueError("a CLOSE spec must be a MARKET order")
                if spec.max_slippage_bps is None:
                    raise ValueError("a CLOSE spec requires max_slippage_bps")
            continue
        if kind is RequestType.CANCEL and not isinstance(spec, CancelSpec):
            raise ValueError("a CANCEL action requires a CancelSpec")
        if kind is RequestType.CANCEL_ALL and not isinstance(spec, CancelAllSpec):
            raise ValueError("a CANCEL_ALL action requires a CancelAllSpec")
        if kind is RequestType.SET_LEVERAGE and not isinstance(spec, SetLeverageSpec):
            raise ValueError("a SET_LEVERAGE action requires a SetLeverageSpec")
