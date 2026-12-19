"""Pure close planning. No I/O and no exchange calls."""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal

from pluri_api.domain.enums import OrderSide, OrderType, PositionSide, TimeInForce
from pluri_api.domain.models import Position
from pluri_api.engine.specs import OrderSpec

NO_POSITION = "NO_POSITION"


class ClosePlanError(ValueError):
    """The close cannot be planned from this snapshot."""


@dataclass(frozen=True)
class ClosePlanItem:
    """One account's close plan. A missing position gets no spec and no leg."""

    account_ref: str
    spec: OrderSpec | None
    reason_code: str | None


def planned_position_side(spec: OrderSpec) -> PositionSide:
    """The position side this close was planned for."""
    if spec.position_side is not None:
        return spec.position_side
    if spec.order_side is OrderSide.SELL:
        return PositionSide.LONG
    return PositionSide.SHORT


def build_close_spec(position: Position, max_slippage_bps: int | None) -> OrderSpec:
    """Build a reduce-only MARKET close of the full snapshotted size."""
    if max_slippage_bps is None:
        raise ClosePlanError("a close requires max_slippage_bps")
    if isinstance(max_slippage_bps, bool) or not isinstance(max_slippage_bps, int):
        raise ClosePlanError("max_slippage_bps must be a positive whole number")
    if max_slippage_bps < 1 or max_slippage_bps > 1000:
        raise ClosePlanError("max_slippage_bps must be between 1 and 1000")
    if position.size <= 0:
        raise ClosePlanError("a close requires a positive position size")
    if not position.instrument.api_tradable:
        raise ClosePlanError("a close requires a tradable perpetual instrument")
    order_side = (
        OrderSide.SELL if position.side is PositionSide.LONG else OrderSide.BUY
    )
    return OrderSpec.model_validate(
        {
            "instrument": position.instrument,
            "order_side": order_side,
            "order_type": OrderType.MARKET,
            "quantity": position.size,
            "limit_price": None,
            "time_in_force": TimeInForce.IOC,
            "reduce_only": True,
            "max_slippage_bps": max_slippage_bps,
            "position_side": position.side,
        }
    )


def plan_close_specs(
    positions: Mapping[str, Position | None],
    max_slippage_bps: int | None,
) -> tuple[ClosePlanItem, ...]:
    """Plan one close spec per account. A flat account is NO_POSITION and gets no leg."""
    items: list[ClosePlanItem] = []
    for account_ref, position in positions.items():
        if position is None:
            items.append(
                ClosePlanItem(
                    account_ref=account_ref, spec=None, reason_code=NO_POSITION
                )
            )
            continue
        items.append(
            ClosePlanItem(
                account_ref=account_ref,
                spec=build_close_spec(position, max_slippage_bps),
                reason_code=None,
            )
        )
    return tuple(items)


def snapshot_quantity(position: Position) -> Decimal:
    """The full snapshotted size. Used by tests and callers that build legs."""
    return position.size
