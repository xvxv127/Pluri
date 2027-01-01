"""Build a stored OPEN action from a successful plan. Pure. No I/O."""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from uuid import UUID

from pluri_api.credentials.store import CredentialMetadata
from pluri_api.domain.enums import OrderType
from pluri_api.domain.models import Instrument, OrderIntent
from pluri_api.engine.enums import LegStatus
from pluri_api.engine.models import Action, Leg
from pluri_api.engine.specs import PLACEHOLDER_CLIENT_ORDER_ID, OrderSpec
from pluri_api.orders.plan import OrderPlan, OrderRequestDraft

_CANNOT_STORE = "order cannot be stored"


def build_action(
    request_id: UUID,
    draft: OrderRequestDraft,
    plan: OrderPlan,
    accounts: dict[UUID, CredentialMetadata],
    instrument: Instrument,
    new_leg_id: Callable[[], UUID],
) -> tuple[Action, dict[UUID, OrderSpec]]:
    """One PENDING leg and one OrderSpec per planned account, in plan order."""
    if not plan.ok:
        raise ValueError(_CANNOT_STORE)
    legs: list[Leg] = []
    specs: dict[UUID, OrderSpec] = {}
    for item in plan.accounts:
        if item.quantity <= 0:
            raise ValueError(_CANNOT_STORE)
        meta = accounts.get(item.account_id)
        if meta is None:
            raise ValueError(_CANNOT_STORE)
        leg_id = new_leg_id()
        legs.append(
            Leg(
                request_id=request_id,
                leg_id=leg_id,
                account_ref=meta.account_ref,
                exchange_code=meta.exchange_code,
                quantity=item.quantity,
                status=LegStatus.PENDING,
                filled_quantity=Decimal("0"),
            )
        )
        slippage = draft.max_slippage_bps if draft.order_type is OrderType.MARKET else None
        intent = OrderIntent(
            client_order_id=PLACEHOLDER_CLIENT_ORDER_ID,
            instrument=instrument,
            order_side=draft.side,
            order_type=draft.order_type,
            quantity=item.quantity,
            limit_price=draft.limit_price,
            time_in_force=draft.time_in_force,
            reduce_only=False,
            leverage=None,
            take_profit=None,
            stop_loss=None,
            max_slippage_bps=slippage,
        )
        specs[leg_id] = OrderSpec.from_intent(intent)
    return Action(request_id=request_id, legs=tuple(legs)), specs
