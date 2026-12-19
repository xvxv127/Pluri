from decimal import Decimal
from uuid import UUID

from pluri_api.domain.enums import (
    MarginMode,
    OrderSide,
    OrderStatus,
    OrderType,
    TimeInForce,
)
from pluri_api.domain.ids import derive_client_order_id
from pluri_api.domain.models import Instrument
from pluri_api.engine.enums import ActorKind, AttemptState, LegStatus, ManualResolution
from pluri_api.engine.machine import apply
from pluri_api.engine.models import (
    Action,
    AdapterNotSent,
    AdapterPlaced,
    AdapterRejected,
    AdapterUnclear,
    Attempt,
    AttemptStarted,
    CancelConfirmed,
    FillUpdate,
    Leg,
    LookupFound,
    LookupNotFound,
    LookupRejected,
    ManualResolved,
    OperationDone,
    OperationNotApplied,
    PreflightFailed,
    ResendRequested,
)
from pluri_api.engine.specs import (
    CancelAllSpec,
    CancelSpec,
    OrderSpec,
    SetLeverageSpec,
)

REQUEST_ID = UUID("11111111-1111-1111-1111-111111111111")
LEG_ID = UUID("22222222-2222-2222-2222-222222222222")
OTHER_LEG_ID = UUID("33333333-3333-3333-3333-333333333333")
QUANTITY = Decimal("1")
ORDER_ID = "oid-1"
CONCLUSIVE = 2_000
NOW_EARLY = 1_000
NOW_LATE = 2_000
CLAIM_ID = "claim1"


def pending_leg(
    *,
    request_id: UUID = REQUEST_ID,
    leg_id: UUID = LEG_ID,
    quantity: Decimal = QUANTITY,
) -> Leg:
    return Leg(
        request_id=request_id,
        leg_id=leg_id,
        account_ref="acct-1",
        exchange_code="hyperliquid",
        quantity=quantity,
        status=LegStatus.PENDING,
        filled_quantity=Decimal("0"),
    )


def default_instrument(exchange_code: str = "hyperliquid") -> Instrument:
    return Instrument.model_validate(
        {
            "canonical_symbol": "BTC-USD",
            "exchange_code": exchange_code,
            "venue_symbol": "BTC",
            "tick_size": "0.1",
            "lot_size": "0.001",
            "min_notional": "10",
            "max_leverage": 50,
            "contract_multiplier": "1",
            "margin_asset": "USDC",
            "api_tradable": True,
        }
    )


def default_spec(
    *,
    exchange_code: str = "hyperliquid",
    quantity: Decimal = QUANTITY,
    limit_price: Decimal = Decimal("12.5"),
) -> OrderSpec:
    return OrderSpec.model_validate(
        {
            "instrument": default_instrument(exchange_code),
            "order_side": OrderSide.BUY,
            "order_type": OrderType.LIMIT,
            "quantity": quantity,
            "limit_price": limit_price,
            "time_in_force": TimeInForce.GTC,
            "reduce_only": False,
        }
    )


def close_spec(
    *,
    exchange_code: str = "hyperliquid",
    quantity: Decimal = QUANTITY,
) -> OrderSpec:
    return OrderSpec.model_validate(
        {
            "instrument": default_instrument(exchange_code),
            "order_side": OrderSide.SELL,
            "order_type": OrderType.MARKET,
            "quantity": quantity,
            "limit_price": None,
            "time_in_force": TimeInForce.IOC,
            "reduce_only": True,
            "max_slippage_bps": 50,
        }
    )


def cancel_spec(*, exchange_code: str = "hyperliquid") -> CancelSpec:
    return CancelSpec(
        instrument=default_instrument(exchange_code),
        target_order_ref="target1",
    )


def cancel_all_spec(
    *,
    exchange_code: str = "hyperliquid",
    instrument: bool = True,
) -> CancelAllSpec:
    return CancelAllSpec(
        exchange_code=exchange_code,
        instrument=default_instrument(exchange_code) if instrument else None,
    )


def leverage_spec(*, exchange_code: str = "hyperliquid") -> SetLeverageSpec:
    return SetLeverageSpec(
        instrument=default_instrument(exchange_code),
        leverage=5,
        margin_mode=MarginMode.CROSS,
    )


def specs_for_action(
    action: Action, spec: OrderSpec | None = None
) -> dict[UUID, OrderSpec]:
    if spec is not None:
        return {leg.leg_id: spec for leg in action.legs}
    return {
        leg.leg_id: default_spec(
            exchange_code=leg.exchange_code, quantity=leg.quantity
        )
        for leg in action.legs
    }


def attempt(
    attempt_no: int,
    state: AttemptState,
    *,
    request_id: UUID = REQUEST_ID,
    leg_id: UUID = LEG_ID,
    exchange_order_id: str | None = None,
    conclusive_after_ms: int | None = None,
    reason: str | None = None,
) -> Attempt:
    return Attempt(
        attempt_no=attempt_no,
        client_order_id=derive_client_order_id(request_id, leg_id, attempt_no),
        state=state,
        not_before_lookup_ms=100,
        conclusive_after_ms=conclusive_after_ms,
        exchange_order_id=exchange_order_id,
        reason=reason,
    )


def leg_in(status: LegStatus, *, filled: str | None = None) -> Leg:
    """A valid representative leg in the given status."""
    base = pending_leg()
    if status is LegStatus.PENDING:
        return base
    if status is LegStatus.SKIPPED_INVALID:
        return apply(base, PreflightFailed(sequence=1, reason="too small"))
    started = apply(
        base,
        AttemptStarted(
            sequence=1, attempt_no=1, not_before_lookup_ms=100, claim_id=CLAIM_ID
        ),
    )
    if status is LegStatus.SENDING:
        return started
    if status is LegStatus.REJECTED:
        return apply(started, AdapterRejected(sequence=2, attempt_no=1, reason="no"))
    if status is LegStatus.FAILED_NOT_SENT:
        return apply(started, AdapterNotSent(sequence=2, attempt_no=1, reason="connect"))
    if status is LegStatus.UNCLEAR:
        return apply(
            started, AdapterUnclear(sequence=2, attempt_no=1, conclusive_after_ms=CONCLUSIVE)
        )
    if status is LegStatus.DONE:
        return apply(started, OperationDone(sequence=2, attempt_no=1))
    if status is LegStatus.NOT_PLACED:
        unclear = leg_in(LegStatus.UNCLEAR)
        return apply(
            unclear, LookupNotFound(sequence=3, attempt_no=1, now_ms=NOW_LATE)
        )
    placed_status = {
        LegStatus.OPEN: OrderStatus.OPEN,
        LegStatus.PARTIALLY_FILLED: OrderStatus.PARTIALLY_FILLED,
        LegStatus.FILLED: OrderStatus.FILLED,
        LegStatus.CANCELLED: OrderStatus.OPEN,
    }.get(status)
    if placed_status is None and status is not LegStatus.NEEDS_REVIEW:
        raise ValueError(f"no builder for {status}")
    fill = {
        LegStatus.OPEN: Decimal("0"),
        LegStatus.PARTIALLY_FILLED: Decimal("0.4"),
        LegStatus.FILLED: Decimal("1"),
        LegStatus.CANCELLED: Decimal("0"),
        LegStatus.NEEDS_REVIEW: Decimal("0"),
    }[status]
    if filled is not None:
        fill = Decimal(filled)
    opened = apply(
        started,
        AdapterPlaced(
            sequence=2,
            attempt_no=1,
            order_status=placed_status or OrderStatus.OPEN,
            filled_quantity=fill if status is not LegStatus.CANCELLED else Decimal("0"),
            exchange_order_id=ORDER_ID,
        ),
    )
    if status is LegStatus.CANCELLED:
        working = opened
        if fill > 0:
            working = apply(
                opened,
                FillUpdate(
                    sequence=3,
                    attempt_no=1,
                    order_status=OrderStatus.PARTIALLY_FILLED,
                    filled_quantity=fill,
                    exchange_order_id=ORDER_ID,
                ),
            )
        return apply(
            working, CancelConfirmed(sequence=working.last_sequence + 1, attempt_no=1)
        )
    if status is LegStatus.NEEDS_REVIEW:
        return apply(
            opened,
            FillUpdate(
                sequence=3,
                attempt_no=1,
                order_status=OrderStatus.FILLED,
                filled_quantity=Decimal("2"),
                exchange_order_id=ORDER_ID,
            ),
        )
    return opened


def next_seq(leg: Leg) -> int:
    return leg.last_sequence + 1


def last_attempt_no(leg: Leg) -> int:
    if not leg.attempts:
        return 1
    return leg.attempts[-1].attempt_no


def sample_event(leg: Leg, event_type: type) -> object:
    sequence = next_seq(leg)
    attempt_no = last_attempt_no(leg)
    if event_type is PreflightFailed:
        return PreflightFailed(sequence=sequence, reason="too small")
    if event_type is AttemptStarted:
        return AttemptStarted(
            sequence=sequence,
            attempt_no=len(leg.attempts) + 1,
            not_before_lookup_ms=100,
            claim_id=CLAIM_ID,
        )
    if event_type is AdapterPlaced:
        return AdapterPlaced(
            sequence=sequence,
            attempt_no=attempt_no,
            order_status=OrderStatus.OPEN,
            filled_quantity=Decimal("0"),
            exchange_order_id=ORDER_ID,
        )
    if event_type is AdapterRejected:
        return AdapterRejected(sequence=sequence, attempt_no=attempt_no, reason="no")
    if event_type is AdapterNotSent:
        return AdapterNotSent(sequence=sequence, attempt_no=attempt_no, reason="connect")
    if event_type is AdapterUnclear:
        return AdapterUnclear(
            sequence=sequence, attempt_no=attempt_no, conclusive_after_ms=CONCLUSIVE
        )
    if event_type is LookupFound:
        return LookupFound(
            sequence=sequence,
            attempt_no=attempt_no,
            order_status=OrderStatus.OPEN,
            filled_quantity=Decimal("0"),
            exchange_order_id=ORDER_ID,
        )
    if event_type is LookupNotFound:
        return LookupNotFound(sequence=sequence, attempt_no=attempt_no, now_ms=NOW_LATE)
    if event_type is LookupRejected:
        return LookupRejected(sequence=sequence, attempt_no=attempt_no, reason="no")
    if event_type is FillUpdate:
        if leg.status is LegStatus.PARTIALLY_FILLED:
            return FillUpdate(
                sequence=sequence,
                attempt_no=attempt_no,
                order_status=OrderStatus.FILLED,
                filled_quantity=QUANTITY,
                exchange_order_id=ORDER_ID,
            )
        if leg.status is LegStatus.FILLED:
            return FillUpdate(
                sequence=sequence,
                attempt_no=attempt_no,
                order_status=OrderStatus.FILLED,
                filled_quantity=QUANTITY,
                exchange_order_id=ORDER_ID,
            )
        if leg.status is LegStatus.DONE:
            return FillUpdate(
                sequence=sequence,
                attempt_no=attempt_no,
                order_status=OrderStatus.OPEN,
                filled_quantity=Decimal("0"),
                exchange_order_id=ORDER_ID,
            )
        return FillUpdate(
            sequence=sequence,
            attempt_no=attempt_no,
            order_status=OrderStatus.PARTIALLY_FILLED,
            filled_quantity=Decimal("0.4"),
            exchange_order_id=ORDER_ID,
        )
    if event_type is CancelConfirmed:
        return CancelConfirmed(sequence=sequence, attempt_no=attempt_no)
    if event_type is ResendRequested:
        return ResendRequested(sequence=sequence, attempt_no=attempt_no, now_ms=NOW_LATE)
    if event_type is OperationDone:
        return OperationDone(sequence=sequence, attempt_no=attempt_no)
    if event_type is OperationNotApplied:
        return OperationNotApplied(
            sequence=sequence, attempt_no=attempt_no, now_ms=NOW_LATE
        )
    if event_type is ManualResolved:
        return ManualResolved(
            sequence=sequence,
            resolution=ManualResolution.FILLED,
            filled_quantity=leg.quantity,
            exchange_order_id=ORDER_ID,
            note="checked",
            actor="op1",
            actor_kind=ActorKind.OPERATOR,
        )
    raise ValueError(f"unknown event type {event_type}")


def with_leg_id(leg: Leg, leg_id: UUID) -> Leg:
    attempts = tuple(
        item.model_copy(
            update={
                "client_order_id": derive_client_order_id(
                    leg.request_id, leg_id, item.attempt_no
                )
            }
        )
        for item in leg.attempts
    )
    return Leg.model_validate({**leg.model_dump(), "leg_id": leg_id, "attempts": attempts})


def action_with(*legs: Leg) -> Action:
    return Action(request_id=REQUEST_ID, legs=legs)
