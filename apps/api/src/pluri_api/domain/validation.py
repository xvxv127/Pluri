"""Check an order intent against the instrument it names.

Venues whose price rules differ from a single tick (to be confirmed per
exchange) call validate_order_against_instrument with enforce_price_tick=False
and apply their own price rules in their adapter.
"""

from decimal import Decimal

from pluri_api.domain.enums import MarketOrderStyle, OrderType
from pluri_api.domain.errors import ValidationFailed
from pluri_api.domain.models import OrderIntent
from pluri_api.domain.money import actual_notional, round_down_to_step, round_price_to_tick


def validate_order_against_instrument(
    intent: OrderIntent,
    reference_price: Decimal | None = None,
    enforce_price_tick: bool = True,
    market_order_style: MarketOrderStyle = MarketOrderStyle.NATIVE_MARKET,
) -> None:
    """Raise ValidationFailed with a short machine code when the intent is not tradable.

    Notional is quantity times price times contract_multiplier. A limit order
    uses limit_price. A market order uses reference_price. A market order on a
    venue that uses IOC_LIMIT_WITH_SLIPPAGE must include max_slippage_bps.
    """
    if (
        market_order_style is MarketOrderStyle.IOC_LIMIT_WITH_SLIPPAGE
        and intent.order_type is OrderType.MARKET
        and intent.max_slippage_bps is None
    ):
        raise ValidationFailed("missing_max_slippage")
    instrument = intent.instrument
    if not instrument.api_tradable:
        raise ValidationFailed("not_tradable")
    if round_down_to_step(intent.quantity, instrument.lot_size) != intent.quantity:
        raise ValidationFailed("quantity_step")
    if intent.leverage is not None and intent.leverage > instrument.max_leverage:
        raise ValidationFailed("leverage_too_high")
    if intent.order_type is OrderType.MARKET:
        if reference_price is None:
            raise ValidationFailed("missing_reference_price")
        price = reference_price
    elif intent.limit_price is None:
        raise ValidationFailed("missing_limit_price")
    else:
        price = intent.limit_price
    notional = actual_notional(intent.quantity, price, instrument.contract_multiplier)
    if notional < instrument.min_notional:
        raise ValidationFailed("notional_too_small")
    if enforce_price_tick and intent.limit_price is not None:
        on_tick = round_price_to_tick(intent.limit_price, instrument.tick_size, "down")
        if on_tick != intent.limit_price:
            raise ValidationFailed("price_tick")
