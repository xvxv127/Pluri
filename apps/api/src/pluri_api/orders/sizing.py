"""Pure notional-to-size conversion. Never rounds a size up."""

from __future__ import annotations

from decimal import ROUND_DOWN, Decimal, localcontext

_INVALID = "size inputs are invalid"


def size_from_notional(notional_usd: Decimal, price: Decimal, size_decimals: int) -> Decimal:
    """Floor notional / price down to size_decimals places.

    Returns Decimal 0 when the floored size is zero. Raises ValueError with a
    fixed message and no values when an input is not usable.
    """
    if not isinstance(notional_usd, Decimal) or notional_usd <= 0:
        raise ValueError(_INVALID)
    if not isinstance(price, Decimal) or price <= 0:
        raise ValueError(_INVALID)
    if isinstance(size_decimals, bool) or not isinstance(size_decimals, int) or size_decimals < 0:
        raise ValueError(_INVALID)
    with localcontext() as ctx:
        ctx.prec = 80
        raw = notional_usd / price
        step = Decimal(1).scaleb(-size_decimals)
        sized = raw.quantize(step, rounding=ROUND_DOWN)
    if sized <= 0:
        return Decimal("0")
    return sized
