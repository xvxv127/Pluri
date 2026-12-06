from decimal import (
    ROUND_CEILING,
    ROUND_DOWN,
    ROUND_FLOOR,
    Decimal,
    InvalidOperation,
    localcontext,
)
from typing import Annotated

from pydantic import AfterValidator, BeforeValidator, PlainSerializer

_DIRECTIONS = {"down": ROUND_FLOOR, "up": ROUND_CEILING}


def parse_decimal(value: object) -> Decimal:
    """Accept Decimal, str, or int. A binary float is always an error."""
    if isinstance(value, bool) or isinstance(value, float):
        raise TypeError("money values must be Decimal, str, or int")
    if isinstance(value, Decimal):
        number = value
    elif isinstance(value, int):
        number = Decimal(value)
    elif isinstance(value, str):
        try:
            number = Decimal(value)
        except InvalidOperation as exc:
            raise ValueError("money value is not a valid decimal") from exc
    else:
        raise TypeError("money values must be Decimal, str, or int")
    if not number.is_finite():
        raise ValueError("money value must be finite")
    return number


def _positive(number: Decimal) -> Decimal:
    if number <= 0:
        raise ValueError("value must be positive")
    return number


def _non_negative(number: Decimal) -> Decimal:
    if number < 0:
        raise ValueError("value must not be negative")
    return number


def _decimal_to_str(number: Decimal) -> str:
    return format(number, "f")


_json_decimal = PlainSerializer(_decimal_to_str, when_used="json", return_type=str)

DecimalValue = Annotated[Decimal, BeforeValidator(parse_decimal), _json_decimal]
PositiveDecimal = Annotated[
    Decimal,
    BeforeValidator(parse_decimal),
    AfterValidator(_positive),
    _json_decimal,
]
NonNegativeDecimal = Annotated[
    Decimal,
    BeforeValidator(parse_decimal),
    AfterValidator(_non_negative),
    _json_decimal,
]


def _units(amount: Decimal, size: Decimal, rounding: str) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = 80
        return (amount / size).to_integral_value(rounding=rounding)


def round_down_to_step(value: object, step: object) -> Decimal:
    """Largest multiple of step that is closer to zero than value, or equal to it."""
    amount = parse_decimal(value)
    size = parse_decimal(step)
    if size <= 0:
        raise ValueError("step must be positive")
    return _units(amount, size, ROUND_DOWN) * size


def round_price_to_tick(price: object, tick: object, direction: str) -> Decimal:
    """Move a price down or up onto a tick. An exact tick is left unchanged."""
    if direction not in _DIRECTIONS:
        raise ValueError("direction must be 'down' or 'up'")
    amount = parse_decimal(price)
    size = parse_decimal(tick)
    if size <= 0:
        raise ValueError("tick must be positive")
    return _units(amount, size, _DIRECTIONS[direction]) * size


def actual_notional(quantity: object, price: object, contract_multiplier: object) -> Decimal:
    qty = parse_decimal(quantity)
    px = parse_decimal(price)
    multiplier = parse_decimal(contract_multiplier)
    with localcontext() as ctx:
        ctx.prec = 80
        return qty * px * multiplier


def quantity_from_notional(
    notional_usd: object,
    price: object,
    lot_size: object,
    contract_multiplier: object,
) -> Decimal:
    """Largest lot multiple whose notional does not exceed notional_usd."""
    budget = parse_decimal(notional_usd)
    px = parse_decimal(price)
    lot = parse_decimal(lot_size)
    multiplier = parse_decimal(contract_multiplier)
    if budget < 0:
        raise ValueError("notional_usd must not be negative")
    if px <= 0:
        raise ValueError("price must be positive")
    if lot <= 0:
        raise ValueError("lot_size must be positive")
    if multiplier <= 0:
        raise ValueError("contract_multiplier must be positive")
    lots = _units(budget, px * multiplier * lot, ROUND_DOWN)
    quantity = lots * lot
    while quantity > 0 and actual_notional(quantity, px, multiplier) > budget:
        quantity -= lot
    return quantity
