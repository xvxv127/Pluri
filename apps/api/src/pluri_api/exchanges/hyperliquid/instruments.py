"""Read-only Hyperliquid perpetual instruments and price/size rules.

Built from a recorded info meta response. No network, no keys, no signing.
The domain Instrument has no field for the venue asset index or szDecimals,
so those stay on HyperliquidPerpetual next to the Instrument.
"""

from decimal import ROUND_DOWN, ROUND_UP, Decimal, localcontext
from enum import StrEnum

from pydantic import Field

from pluri_api.domain.errors import ValidationFailed
from pluri_api.domain.models import DomainModel, Instrument
from pluri_api.domain.money import parse_decimal

EXCHANGE_CODE = "hyperliquid"
# Official perp rule: at most 6 decimal places, reduced by szDecimals.
_PERP_MAX_DECIMALS = 6
_MAX_SIG_FIGS = 5
# TODO VERIFY: the recorded meta sets collateralToken to 0 and does not name it.
# The exchange matrix measures volume in USDC, so the margin asset is USDC until
# a spot token list confirms that index 0 is USDC.
_MARGIN_ASSET = "USDC"
_CONTRACT_MULTIPLIER = Decimal("1")


class PriceDirection(StrEnum):
    """Which valid price the caller wants. The function does not choose a side."""

    DOWN = "down"
    UP = "up"
    NEAREST = "nearest"


class HyperliquidPerpetual(DomainModel):
    """One perp from the meta universe, in that list's order.

    asset_index is the entry's position. sz_decimals is the venue size scale.
    Neither fits on Instrument, so they stay here, with the isolated-only flag,
    the margin table id, and the unverified k-prefix unit scale.
    """

    instrument: Instrument
    asset_index: int = Field(ge=0)
    sz_decimals: int = Field(ge=0, le=_PERP_MAX_DECIMALS)
    isolated_only: bool
    margin_table_id: int | None
    unit_scale_unverified: bool


def parse_universe(raw: dict[str, object]) -> list[HyperliquidPerpetual]:
    """Turn a meta object into perpetuals. Order is the universe order."""
    if not isinstance(raw, dict):
        raise ValidationFailed("meta response must be an object")
    universe = raw.get("universe")
    if not isinstance(universe, list):
        raise ValidationFailed("universe must be a list")
    if len(universe) == 0:
        raise ValidationFailed("universe is empty")
    parsed: list[HyperliquidPerpetual] = []
    seen: dict[str, int] = {}
    for position, entry in enumerate(universe):
        perpetual = _parse_entry(position, entry)
        previous = seen.get(perpetual.instrument.venue_symbol)
        if previous is not None:
            raise ValidationFailed(
                f"universe entry {position} repeats a name used at entry {previous}"
            )
        seen[perpetual.instrument.venue_symbol] = position
        parsed.append(perpetual)
    return parsed


def is_valid_price(price: object, sz_decimals: int) -> bool:
    """Whether a perp price meets the official tick rule.

    A positive price is valid when it is an integer, or when it has at most
    5 significant figures and at most (6 - szDecimals) decimal places.
    Leading zeros do not count. When the integer part already has 5 or more
    digits, only a whole number is valid.
    """
    _check_sz_decimals(sz_decimals)
    number = _finite(price)
    if number <= 0:
        return False
    return _price_ok(number, sz_decimals)


def is_valid_size(size: object, sz_decimals: int) -> bool:
    """A size is valid when it is positive and has at most szDecimals places."""
    _check_sz_decimals(sz_decimals)
    number = _finite(size)
    if number <= 0:
        return False
    return _decimal_places(number) <= sz_decimals


def round_price(price: object, sz_decimals: int, direction: PriceDirection) -> Decimal:
    """Nearest valid perp price in the caller's direction.

    An already valid price is returned unchanged. A tie for NEAREST uses the
    lower price. Nothing is sent to a venue.
    """
    _check_sz_decimals(sz_decimals)
    if not isinstance(direction, PriceDirection):
        raise ValidationFailed("direction must be DOWN, UP, or NEAREST")
    number = _finite(price)
    if number <= 0:
        raise ValidationFailed("price must be positive")
    if _price_ok(number, sz_decimals):
        return _canonical(number)
    step = _price_step(number, sz_decimals)
    if direction is PriceDirection.NEAREST:
        lower = _try_move(number, step, ROUND_DOWN, sz_decimals)
        upper = _try_move(number, step, ROUND_UP, sz_decimals)
        if lower is None and upper is None:
            raise ValidationFailed("rounded price is zero")
        if lower is None:
            return upper
        if upper is None:
            return lower
        if abs(number - lower) <= abs(upper - number):
            return lower
        return upper
    rounding = ROUND_DOWN if direction is PriceDirection.DOWN else ROUND_UP
    return _move(number, step, rounding, sz_decimals)


def slippage_limit_price(
    mid: object,
    max_slippage_bps: object,
    is_buy: bool,
    sz_decimals: int,
) -> Decimal:
    """Protective IOC limit from a mid and a slippage cap.

    BUY is mid * (1 + bps/10000), rounded down. SELL is mid * (1 - bps/10000),
    rounded up. Rounding never loosens the exact cap.
    """
    _check_sz_decimals(sz_decimals)
    if not isinstance(is_buy, bool):
        raise ValidationFailed("is_buy must be a boolean")
    if isinstance(max_slippage_bps, bool) or not isinstance(max_slippage_bps, int):
        raise ValidationFailed("max_slippage_bps must be a whole number")
    if max_slippage_bps < 1 or max_slippage_bps > 1000:
        raise ValidationFailed("max_slippage_bps must be from 1 to 1000")
    mid_price = _finite(mid)
    if mid_price <= 0:
        raise ValidationFailed("hyperliquid mid price is not usable")
    with localcontext() as ctx:
        ctx.prec = 80
        slip = Decimal(max_slippage_bps) / Decimal(10000)
        if is_buy:
            exact = mid_price * (Decimal(1) + slip)
            direction = PriceDirection.DOWN
        else:
            exact = mid_price * (Decimal(1) - slip)
            direction = PriceDirection.UP
    if exact <= 0:
        raise ValidationFailed("hyperliquid market cap price is not usable")
    rounded = round_price(exact, sz_decimals, direction)
    if rounded <= 0 or not is_valid_price(rounded, sz_decimals):
        raise ValidationFailed("hyperliquid market cap price is not valid")
    if is_buy and rounded > exact:
        raise ValidationFailed("hyperliquid market cap price is looser than the slippage cap")
    if not is_buy and rounded < exact:
        raise ValidationFailed("hyperliquid market cap price is looser than the slippage cap")
    return rounded


def format_wire_decimal(value: Decimal) -> str:
    """Plain decimal text: no exponent and no trailing zeros.

    100000 stays 100000, not 1E+5. 1.500 becomes 1.5. Zero and negative zero are 0.
    Only a finite Decimal is accepted.
    VERIFY: the exact wire format rules against the official signing docs
    when we build order placement.
    """
    if not isinstance(value, Decimal):
        raise ValidationFailed("wire decimal must be a Decimal")
    if not value.is_finite():
        raise ValidationFailed("wire decimal must be finite")
    plain = format(value, "f")
    if "." in plain:
        plain = plain.rstrip("0").rstrip(".")
    if plain in {"", "-0"}:
        return "0"
    return plain


def round_size(size: object, sz_decimals: int) -> Decimal:
    """Largest valid size at or below the input. Raises when that size is zero."""
    _check_sz_decimals(sz_decimals)
    number = _finite(size)
    if number <= 0:
        raise ValidationFailed("size must be positive")
    if _decimal_places(number) <= sz_decimals:
        return _canonical(number)
    step = Decimal(1).scaleb(-sz_decimals)
    rounded = _quantize(number, step, ROUND_DOWN)
    if rounded <= 0:
        raise ValidationFailed("size rounds down to zero")
    return _canonical(rounded)


def _parse_entry(position: int, entry: object) -> HyperliquidPerpetual:
    if not isinstance(entry, dict):
        raise ValidationFailed(f"universe entry {position} must be an object")
    name = _name(position, entry.get("name"))
    sz_decimals = _whole_number(position, "szDecimals", entry.get("szDecimals"), minimum=0)
    if sz_decimals > _PERP_MAX_DECIMALS:
        raise ValidationFailed(
            f"universe entry {position} has szDecimals above {_PERP_MAX_DECIMALS}"
        )
    max_leverage = _whole_number(position, "maxLeverage", entry.get("maxLeverage"), minimum=1)
    # isDelisted is the only tradability flag in the recorded meta.
    tradable = not _optional_bool(position, "isDelisted", entry)
    isolated_only = _optional_bool(position, "onlyIsolated", entry)
    # TODO VERIFY: third-party guides mention a $10 minimum order value.
    # That figure is not in the official tick-and-lot documentation, so it is not applied.
    # tick_size is the finest decimal place (10 to the power of szDecimals - 6).
    # Significant figures can make the real step coarser. When the integer part
    # has 5 or more digits, the step is 1. Use is_valid_price for the real rule.
    instrument = Instrument(
        canonical_symbol=name,
        exchange_code=EXCHANGE_CODE,
        venue_symbol=name,
        tick_size=Decimal(1).scaleb(-(_PERP_MAX_DECIMALS - sz_decimals)),
        lot_size=Decimal(1).scaleb(-sz_decimals),
        min_notional=Decimal("0"),
        max_leverage=max_leverage,
        contract_multiplier=_CONTRACT_MULTIPLIER,
        margin_asset=_MARGIN_ASSET,
        api_tradable=tradable,
    )
    return HyperliquidPerpetual(
        instrument=instrument,
        asset_index=position,
        sz_decimals=sz_decimals,
        isolated_only=isolated_only,
        margin_table_id=_margin_table_id(position, entry),
        unit_scale_unverified=_unit_scale_unverified(name),
    )


def _name(position: int, value: object) -> str:
    if not isinstance(value, str) or value.strip() == "" or value != value.strip():
        raise ValidationFailed(f"universe entry {position} is missing name")
    if len(value) > 128:
        raise ValidationFailed(f"universe entry {position} has a name that is too long")
    return value


def _whole_number(position: int, field: str, value: object, minimum: int) -> int:
    if value is None:
        raise ValidationFailed(f"universe entry {position} is missing {field}")
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationFailed(f"universe entry {position} has {field} that is not a whole number")
    if value < minimum:
        raise ValidationFailed(f"universe entry {position} has {field} {value}")
    return value


def _optional_bool(position: int, field: str, entry: dict[str, object]) -> bool:
    if field not in entry:
        return False
    value = entry[field]
    if not isinstance(value, bool):
        raise ValidationFailed(f"universe entry {position} has {field} that is not a boolean")
    return value


def _margin_table_id(position: int, entry: dict[str, object]) -> int | None:
    if "marginTableId" not in entry:
        return None
    value = entry["marginTableId"]
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationFailed(
            f"universe entry {position} has marginTableId that is not a whole number"
        )
    return value


def _unit_scale_unverified(name: str) -> bool:
    # kPEPE-style names. The multiple of the base unit is not in the official docs.
    return len(name) >= 2 and name[0] == "k" and name[1].isupper()


def _check_sz_decimals(sz_decimals: int) -> None:
    if isinstance(sz_decimals, bool) or not isinstance(sz_decimals, int):
        raise ValidationFailed("sz_decimals must be a whole number")
    if sz_decimals < 0 or sz_decimals > _PERP_MAX_DECIMALS:
        raise ValidationFailed(f"sz_decimals must be from 0 to {_PERP_MAX_DECIMALS}")


def _finite(value: object) -> Decimal:
    try:
        return parse_decimal(value)
    except TypeError:
        kind = type(value).__name__
        raise ValidationFailed(
            f"price or size must be a Decimal, str, or int, not a {kind}"
        ) from None
    except ValueError:
        raise ValidationFailed("price or size must be a finite decimal") from None


def _canonical(number: Decimal) -> Decimal:
    normalized = number.normalize()
    if normalized == 0:
        return Decimal(0)
    return normalized


def _decimal_places(number: Decimal) -> int:
    exponent = _canonical(number).as_tuple().exponent
    if not isinstance(exponent, int) or exponent >= 0:
        return 0
    return -exponent


def _sig_figs(number: Decimal) -> int:
    return len(_canonical(number).as_tuple().digits)


def _integer_digits(number: Decimal) -> int:
    absolute = number.copy_abs()
    if absolute < 1:
        return 0
    return absolute.adjusted() + 1


def _price_ok(number: Decimal, sz_decimals: int) -> bool:
    if _decimal_places(number) == 0:
        return True
    if _decimal_places(number) > _PERP_MAX_DECIMALS - sz_decimals:
        return False
    return _sig_figs(number) <= _MAX_SIG_FIGS


def _price_step(number: Decimal, sz_decimals: int) -> Decimal:
    # Five or more digits before the decimal point: only a whole number is valid.
    if _integer_digits(number) >= _MAX_SIG_FIGS:
        return Decimal(1)
    decimal_step = Decimal(1).scaleb(-(_PERP_MAX_DECIMALS - sz_decimals))
    sig_step = Decimal(1).scaleb(number.copy_abs().adjusted() - (_MAX_SIG_FIGS - 1))
    if sig_step > decimal_step:
        return sig_step
    return decimal_step


def _quantize(number: Decimal, step: Decimal, rounding: str) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = 80
        units = (number / step).to_integral_value(rounding=rounding)
        return units * step


def _try_move(
    number: Decimal,
    step: Decimal,
    rounding: str,
    sz_decimals: int,
) -> Decimal | None:
    try:
        return _move(number, step, rounding, sz_decimals)
    except ValidationFailed:
        return None


def _move(number: Decimal, step: Decimal, rounding: str, sz_decimals: int) -> Decimal:
    rounded = _canonical(_quantize(number, step, rounding))
    if rounded <= 0:
        raise ValidationFailed("rounded price is zero")
    if not _price_ok(rounded, sz_decimals):
        raise ValidationFailed("rounded price is not a valid perp price")
    return rounded
