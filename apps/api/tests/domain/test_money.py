import time
from decimal import Decimal, localcontext
from fractions import Fraction
from math import ceil, floor

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import BaseModel, ValidationError

from pluri_api.domain.money import (
    DecimalValue,
    NonNegativeDecimal,
    PositiveDecimal,
    actual_notional,
    parse_decimal,
    quantity_from_notional,
    round_down_to_step,
    round_price_to_tick,
)

_positive = st.decimals(
    min_value=Decimal("0.01"),
    max_value=Decimal("1000000"),
    allow_nan=False,
    allow_infinity=False,
    places=6,
)
_budget = st.decimals(
    min_value=Decimal("0"),
    max_value=Decimal("1000000"),
    allow_nan=False,
    allow_infinity=False,
    places=8,
)


def test_round_down_to_step_moves_toward_zero() -> None:
    assert round_down_to_step("1.29", "0.1") == Decimal("1.2")
    assert round_down_to_step(10, 3) == Decimal("9")
    assert round_down_to_step(Decimal("-1.29"), Decimal("0.1")) == Decimal("-1.2")
    assert round_down_to_step("0.5", "1") == Decimal("0")
    assert round_down_to_step("1.20", "0.1") == Decimal("1.2")


def test_round_down_to_step_rejects_bad_step() -> None:
    with pytest.raises(ValueError, match="step must be positive"):
        round_down_to_step("1", "0")
    with pytest.raises(ValueError, match="step must be positive"):
        round_down_to_step("1", "-0.1")


def test_round_price_to_tick() -> None:
    assert round_price_to_tick("100.01", "0.05", "down") == Decimal("100.00")
    assert round_price_to_tick("100.01", "0.05", "up") == Decimal("100.05")
    assert round_price_to_tick("100.05", "0.05", "down") == Decimal("100.05")
    assert round_price_to_tick("100.05", "0.05", "up") == Decimal("100.05")
    assert round_price_to_tick("-1.27", "0.1", "down") == Decimal("-1.3")
    assert round_price_to_tick("-1.27", "0.1", "up") == Decimal("-1.2")


def test_round_price_to_tick_rejects_bad_inputs() -> None:
    with pytest.raises(ValueError, match="direction"):
        round_price_to_tick("1", "0.1", "sideways")
    with pytest.raises(ValueError, match="tick must be positive"):
        round_price_to_tick("1", "0", "down")


def test_one_thousand_dollars_at_one_hundred_fifty() -> None:
    quantity = quantity_from_notional("1000", "150.37", "0.01", "1")
    assert quantity == Decimal("6.65")
    assert actual_notional(quantity, "150.37", "1") == Decimal("999.9605")
    assert actual_notional(quantity + Decimal("0.01"), "150.37", "1") > Decimal("1000")


def test_quantity_from_notional_respects_contract_multiplier() -> None:
    quantity = quantity_from_notional(1000, 50, "0.1", 10)
    assert quantity == Decimal("2.0")
    assert actual_notional(quantity, 50, 10) == Decimal("1000")


def test_quantity_is_zero_when_one_lot_does_not_fit() -> None:
    assert quantity_from_notional("10", "150", "0.1", "1") == Decimal("0")


@pytest.mark.parametrize(
    "fn,args",
    [
        (round_down_to_step, (1.2, "0.1")),
        (round_down_to_step, ("1.2", 0.1)),
        (round_price_to_tick, (1.2, "0.1", "down")),
        (round_price_to_tick, ("1.2", 0.1, "up")),
        (quantity_from_notional, (1.0, "2", "0.1", "1")),
        (quantity_from_notional, ("10", 2.0, "0.1", "1")),
        (quantity_from_notional, ("10", "2", 0.1, "1")),
        (quantity_from_notional, ("10", "2", "0.1", 1.0)),
        (actual_notional, (1.0, "2", "1")),
        (actual_notional, ("1", 2.0, "1")),
        (actual_notional, ("1", "2", 1.5)),
    ],
)
def test_floats_are_rejected(fn, args) -> None:
    with pytest.raises(TypeError):
        fn(*args)


def test_bool_and_non_finite_values_are_rejected() -> None:
    with pytest.raises(TypeError):
        round_down_to_step(True, "1")
    with pytest.raises(ValueError):
        round_down_to_step("NaN", "1")
    with pytest.raises(ValueError):
        actual_notional("Infinity", "1", "1")


@given(notional=_budget, price=_positive, lot=_positive, multiplier=_positive)
@settings(max_examples=200, deadline=None)
def test_quantity_never_exceeds_requested_notional(notional, price, lot, multiplier) -> None:
    quantity = quantity_from_notional(notional, price, lot, multiplier)
    assert quantity >= 0
    with localcontext() as ctx:
        ctx.prec = 80
        assert (quantity / lot) == (quantity / lot).to_integral_value()
        assert quantity * price * multiplier <= notional
        assert (quantity + lot) * price * multiplier > notional
    assert actual_notional(quantity, price, multiplier) <= notional


class _MoneySample(BaseModel):
    amount: DecimalValue
    positive: PositiveDecimal
    non_negative: NonNegativeDecimal


@pytest.mark.parametrize("bad", [1.25, True, ["1"]])
@pytest.mark.parametrize("field", ["amount", "positive", "non_negative"])
def test_model_fields_raise_validation_error_for_bad_types(field: str, bad: object) -> None:
    payload = {"amount": "1", "positive": "1", "non_negative": "0", field: bad}
    with pytest.raises(ValidationError):
        _MoneySample.model_validate(payload)


def test_direct_parse_still_rejects_a_float_with_type_error() -> None:
    with pytest.raises(TypeError):
        parse_decimal(1.5)


def test_oversized_exponent_string_is_rejected_quickly() -> None:
    started = time.perf_counter()
    with pytest.raises(ValueError, match="out of range"):
        parse_decimal("1e999999999")
    assert time.perf_counter() - started < 0.05


def test_more_than_18_decimal_places_is_rejected() -> None:
    with pytest.raises(ValueError, match="decimal places"):
        parse_decimal("1e-19")
    assert parse_decimal("1e-18") == Decimal("1e-18")


def test_too_many_significant_digits_is_rejected() -> None:
    with pytest.raises(ValueError, match="significant digits"):
        parse_decimal("1" * 41)


def test_absolute_value_above_10_to_the_18_is_rejected() -> None:
    assert parse_decimal("1e18") == Decimal("1e18")
    assert parse_decimal("-1e18") == Decimal("-1e18")
    with pytest.raises(ValueError, match="exceeds"):
        parse_decimal("1e19")
    with pytest.raises(ValueError, match="exceeds"):
        parse_decimal("-1000000000000000001")


def test_negative_zero_is_normalized() -> None:
    parsed = parse_decimal(Decimal("-0"))
    assert parsed == 0
    assert parsed.is_signed() is False
    rounded = round_down_to_step(Decimal("-0.04"), Decimal("0.1"))
    assert rounded == 0
    assert rounded.is_signed() is False
    notional = actual_notional(Decimal("-0"), "2", "3")
    assert notional == 0
    assert notional.is_signed() is False


def test_zero_budget_returns_zero() -> None:
    assert quantity_from_notional("0", "150.37", "0.01", "1") == 0


def test_budget_below_one_lot_returns_zero() -> None:
    assert quantity_from_notional("10", "150", "0.1", "1") == 0


_signed = st.decimals(
    min_value=Decimal("-1000000"),
    max_value=Decimal("1000000"),
    allow_nan=False,
    allow_infinity=False,
    places=6,
)
_step = st.decimals(
    min_value=Decimal("0.000001"),
    max_value=Decimal("1000"),
    allow_nan=False,
    allow_infinity=False,
    places=6,
)


def _ref_toward_zero(value: Fraction, step: Fraction) -> Fraction:
    return int(value / step) * step


@given(value=_signed, step=_step)
@settings(max_examples=150, deadline=None)
def test_round_down_matches_fraction(value: Decimal, step: Decimal) -> None:
    result = round_down_to_step(value, step)
    expected = _ref_toward_zero(Fraction(value), Fraction(step))
    assert Fraction(result) == expected
    assert Fraction(result) / Fraction(step) == int(Fraction(result) / Fraction(step))


@given(price=_signed, tick=_step)
@settings(max_examples=150, deadline=None)
def test_round_price_matches_fraction(price: Decimal, tick: Decimal) -> None:
    down = round_price_to_tick(price, tick, "down")
    up = round_price_to_tick(price, tick, "up")
    ratio = Fraction(price) / Fraction(tick)
    assert Fraction(down) == floor(ratio) * Fraction(tick)
    assert Fraction(up) == ceil(ratio) * Fraction(tick)


@given(notional=_budget, price=_positive, lot=_positive, multiplier=_positive)
@settings(max_examples=150, deadline=None)
def test_quantity_matches_fraction(
    notional: Decimal,
    price: Decimal,
    lot: Decimal,
    multiplier: Decimal,
) -> None:
    quantity = quantity_from_notional(notional, price, lot, multiplier)
    reference = int(Fraction(notional) / (Fraction(price) * Fraction(multiplier) * Fraction(lot)))
    expected = reference * Fraction(lot)
    assert Fraction(quantity) == expected
    assert quantity >= 0
    assert Fraction(quantity) / Fraction(lot) == reference
    spent = Fraction(quantity) * Fraction(price) * Fraction(multiplier)
    assert spent <= Fraction(notional)
    larger = spent + Fraction(lot) * Fraction(price) * Fraction(multiplier)
    assert larger > Fraction(notional)
