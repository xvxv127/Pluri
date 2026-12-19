"""Hyperliquid instrument parsing and price/size rules. No network."""

import json
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from pluri_api.domain.errors import ValidationFailed
from pluri_api.exchanges.hyperliquid.instruments import (
    PriceDirection,
    format_wire_decimal,
    is_valid_price,
    is_valid_size,
    parse_universe,
    round_price,
    round_size,
    slippage_limit_price,
)

FIXTURE_DIR = Path(__file__).resolve().parents[2] / "fixtures" / "hyperliquid" / "testnet"
MAINNET_FIXTURE_DIR = Path(__file__).resolve().parents[2] / "fixtures" / "hyperliquid" / "mainnet"
# Keys present in the recorded testnet universe on 2026-12-06. A new key should be noticed.
RECORDED_UNIVERSE_KEYS = frozenset(
    {
        "name",
        "szDecimals",
        "maxLeverage",
        "marginTableId",
        "isDelisted",
        "onlyIsolated",
        "marginMode",
    }
)
# Keys present in the recorded mainnet universe on 2026-12-06. A new key should be noticed.
RECORDED_MAINNET_UNIVERSE_KEYS = frozenset(
    {
        "name",
        "szDecimals",
        "maxLeverage",
        "marginTableId",
        "isDelisted",
        "onlyIsolated",
        "marginMode",
    }
)


def _meta() -> dict[str, object]:
    return json.loads((FIXTURE_DIR / "meta.json").read_text(encoding="utf-8"))


def _ctx_meta() -> dict[str, object]:
    payload = json.loads((FIXTURE_DIR / "meta_and_asset_ctxs.json").read_text(encoding="utf-8"))
    return payload[0]


def test_recorded_universe_keys_are_unchanged() -> None:
    universe = _meta()["universe"]
    assert isinstance(universe, list)
    seen: set[str] = set()
    for entry in universe:
        assert isinstance(entry, dict)
        seen.update(entry)
    assert seen == RECORDED_UNIVERSE_KEYS


def test_parse_recorded_meta_keeps_order_and_index() -> None:
    raw = _meta()
    universe = raw["universe"]
    assert isinstance(universe, list)
    parsed = parse_universe(raw)
    assert len(parsed) == len(universe) == 213
    assert [item.asset_index for item in parsed] == list(range(213))
    assert [item.instrument.venue_symbol for item in parsed] == [
        entry["name"] for entry in universe
    ]
    assert parsed[0].instrument.venue_symbol == "SOL"
    assert parsed[0].sz_decimals == 2
    assert parsed[1].instrument.venue_symbol == "APT"
    assert parsed[1].sz_decimals == 2
    assert all(item.instrument.max_leverage > 0 for item in parsed)
    assert len({item.instrument.venue_symbol for item in parsed}) == len(parsed)
    by_name = {item.instrument.venue_symbol: item for item in parsed}
    assert by_name["MATIC"].instrument.api_tradable is False
    assert by_name["SOL"].instrument.api_tradable is True
    assert by_name["PURR"].instrument.api_tradable is True


def test_meta_and_asset_ctxs_universe_matches_meta() -> None:
    assert parse_universe(_ctx_meta()) == parse_universe(_meta())


def test_missing_name_names_the_entry() -> None:
    with pytest.raises(ValidationFailed, match="universe entry 0 is missing name"):
        parse_universe({"universe": [{"szDecimals": 2, "maxLeverage": 10}]})


@pytest.mark.parametrize("sz_decimals", [-1, True, 1.5, "2"])
def test_sz_decimals_must_be_a_non_negative_integer(sz_decimals: object) -> None:
    with pytest.raises(ValidationFailed, match="universe entry 0"):
        parse_universe(
            {"universe": [{"name": "SOL", "szDecimals": sz_decimals, "maxLeverage": 10}]}
        )


def test_max_leverage_zero_is_rejected() -> None:
    with pytest.raises(ValidationFailed, match="universe entry 0 has maxLeverage 0"):
        parse_universe({"universe": [{"name": "SOL", "szDecimals": 2, "maxLeverage": 0}]})


def test_delisted_and_isolated_flags_must_be_booleans() -> None:
    base = {"name": "SOL", "szDecimals": 2, "maxLeverage": 10}
    with pytest.raises(ValidationFailed, match="universe entry 1 has isDelisted"):
        parse_universe(
            {"universe": [base, {**base, "name": "APT", "isDelisted": "yes"}]}
        )
    with pytest.raises(ValidationFailed, match="universe entry 0 has onlyIsolated"):
        parse_universe({"universe": [{**base, "onlyIsolated": 1}]})


def test_recorded_flags_match_the_meta() -> None:
    universe = _meta()["universe"]
    assert isinstance(universe, list)
    parsed = parse_universe(_meta())
    isolated = [entry["name"] for entry in universe if entry.get("onlyIsolated") is True]
    assert len(isolated) == 18
    assert [item.instrument.venue_symbol for item in parsed if item.isolated_only] == isolated
    delisted = [
        index for index, entry in enumerate(universe) if entry.get("isDelisted") is True
    ]
    assert len(delisted) == 54
    delisted_set = set(delisted)
    for index in delisted:
        assert parsed[index].asset_index == index
        assert parsed[index].instrument.api_tradable is False
    assert all(
        item.instrument.api_tradable is True
        for index, item in enumerate(parsed)
        if index not in delisted_set
    )
    assert all(isinstance(item.margin_table_id, int) for item in parsed)
    flagged = [item.instrument.venue_symbol for item in parsed if item.unit_scale_unverified]
    assert flagged == ["kPEPE", "kSHIB", "kBONK", "kLUNC", "kDOGS", "kNEIRO"]


def _mainnet_meta() -> dict[str, object]:
    return json.loads((MAINNET_FIXTURE_DIR / "meta.json").read_text(encoding="utf-8"))


def test_recorded_mainnet_universe_keys_are_unchanged() -> None:
    universe = _mainnet_meta()["universe"]
    assert isinstance(universe, list)
    seen: set[str] = set()
    for entry in universe:
        assert isinstance(entry, dict)
        seen.update(entry)
    assert seen == RECORDED_MAINNET_UNIVERSE_KEYS


def test_parse_recorded_mainnet_meta() -> None:
    raw = _mainnet_meta()
    universe = raw["universe"]
    assert isinstance(universe, list)
    parsed = parse_universe(raw)
    assert len(parsed) == len(universe)
    assert [item.asset_index for item in parsed] == list(range(len(universe)))
    assert [item.instrument.venue_symbol for item in parsed] == [
        entry["name"] for entry in universe
    ]


def _token_at_index_zero(spot: dict[str, object]) -> dict[str, object]:
    tokens = spot["tokens"]
    assert isinstance(tokens, list)
    matches = [token for token in tokens if isinstance(token, dict) and token.get("index") == 0]
    assert len(matches) == 1
    token = matches[0]
    assert isinstance(token, dict)
    return token


@pytest.mark.parametrize(
    ("folder", "recorded_name"),
    [
        (FIXTURE_DIR, "USDC"),
        (MAINNET_FIXTURE_DIR, "USDC"),
    ],
)
def test_recorded_spot_token_index_zero_names_the_collateral_token(
    folder: Path,
    recorded_name: str,
) -> None:
    spot = json.loads((folder / "spot_meta.json").read_text(encoding="utf-8"))
    meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    assert isinstance(spot, dict)
    assert isinstance(meta, dict)
    token = _token_at_index_zero(spot)
    assert token["name"] == recorded_name
    assert token["index"] == meta["collateralToken"]


def test_format_wire_decimal_is_plain() -> None:
    assert format_wire_decimal(Decimal("1E+5")) == "100000"
    assert format_wire_decimal(Decimal("1E-7")) == "0.0000001"
    assert format_wire_decimal(Decimal("1.500")) == "1.5"
    assert format_wire_decimal(Decimal("0.0010")) == "0.001"
    assert format_wire_decimal(Decimal("0")) == "0"
    assert format_wire_decimal(Decimal("-0")) == "0"


@pytest.mark.parametrize(
    "bad",
    [
        1.5,
        100,
        "1",
        True,
        False,
        Decimal("NaN"),
        Decimal("sNaN"),
        Decimal("Infinity"),
        Decimal("-Infinity"),
    ],
)
def test_format_wire_decimal_rejects_non_finite_decimals(bad: object) -> None:
    with pytest.raises(ValidationFailed, match="wire decimal"):
        format_wire_decimal(bad)


def test_universe_must_be_a_non_empty_list() -> None:
    with pytest.raises(ValidationFailed, match="universe must be a list"):
        parse_universe({"universe": {"name": "SOL"}})
    with pytest.raises(ValidationFailed, match="universe is empty"):
        parse_universe({"universe": []})


def test_official_price_and_size_examples() -> None:
    assert is_valid_price(Decimal("97000.5"), 5) is False
    assert is_valid_price(Decimal("97000.55"), 5) is False
    assert is_valid_price(Decimal("97001"), 5) is True
    assert is_valid_price(Decimal("123456"), 0) is True
    assert is_valid_price(Decimal("1234.5"), 0) is True
    assert is_valid_price(Decimal("1234.56"), 0) is False
    assert is_valid_price(Decimal("0.001234"), 0) is True
    assert is_valid_price(Decimal("0.0012345"), 0) is False
    assert is_valid_size(Decimal("1.001"), 3) is True
    assert is_valid_size(Decimal("1.0001"), 3) is False


def test_price_and_size_boundaries() -> None:
    assert is_valid_price(Decimal("0"), 0) is False
    assert is_valid_price(Decimal("-1"), 0) is False
    assert is_valid_price(Decimal("0.0000001"), 0) is False
    assert is_valid_price(Decimal("999999999999"), 0) is True
    assert is_valid_size(Decimal("0"), 3) is False
    assert is_valid_size(Decimal("-1"), 3) is False
    with pytest.raises(ValidationFailed, match="not a float"):
        is_valid_price(1.5, 0)
    with pytest.raises(ValidationFailed, match="not a float"):
        is_valid_size(1.5, 3)


def test_round_price_and_size_do_not_change_valid_values() -> None:
    assert round_price(Decimal("1234.5"), 0, PriceDirection.DOWN) == Decimal("1234.5")
    assert round_price(Decimal("1234.56"), 0, PriceDirection.DOWN) == Decimal("1234.5")
    assert round_price(Decimal("1234.56"), 0, PriceDirection.UP) == Decimal("1234.6")
    assert round_price(Decimal("1234.56"), 0, PriceDirection.NEAREST) == Decimal("1234.6")
    assert round_price(Decimal("1234.55"), 0, PriceDirection.NEAREST) == Decimal("1234.5")
    assert round_price(Decimal("97000.55"), 5, PriceDirection.DOWN) == Decimal("97000")
    assert round_price(Decimal("97000.55"), 5, PriceDirection.UP) == Decimal("97001")
    assert round_price(Decimal("97000.55"), 5, PriceDirection.NEAREST) == Decimal("97001")
    assert round_price(Decimal("99999.5"), 5, PriceDirection.UP) == Decimal("100000")
    assert round_price(Decimal("123456.7"), 0, PriceDirection.DOWN) == Decimal("123456")
    assert round_price(Decimal("0.0012345"), 0, PriceDirection.DOWN) == Decimal("0.001234")
    assert round_size(Decimal("1.001"), 3) == Decimal("1.001")
    assert round_size(Decimal("1.0001"), 3) == Decimal("1")
    with pytest.raises(ValidationFailed, match="zero"):
        round_size(Decimal("0.0001"), 3)


_prices = st.decimals(
    min_value=Decimal("0.000001"),
    max_value=Decimal("1000000"),
    allow_nan=False,
    allow_infinity=False,
    places=8,
)
_sizes = st.decimals(
    min_value=Decimal("0.0000001"),
    max_value=Decimal("100000"),
    allow_nan=False,
    allow_infinity=False,
    places=8,
)
_scales = st.integers(min_value=0, max_value=6)


@given(price=_prices, sz_decimals=_scales, direction=st.sampled_from(list(PriceDirection)))
@settings(max_examples=500, deadline=None)
def test_round_price_stays_on_a_valid_price(
    price: Decimal,
    sz_decimals: int,
    direction: PriceDirection,
) -> None:
    try:
        result = round_price(price, sz_decimals, direction)
    except ValidationFailed:
        assert direction is PriceDirection.DOWN
        return
    assert is_valid_price(result, sz_decimals) is True
    if direction is PriceDirection.DOWN:
        assert result <= price
        return
    if direction is PriceDirection.UP:
        assert result >= price
        return
    upper = round_price(price, sz_decimals, PriceDirection.UP)
    try:
        lower = round_price(price, sz_decimals, PriceDirection.DOWN)
    except ValidationFailed:
        assert result == upper
        return
    assert lower <= result <= upper
    assert abs(result - price) <= (upper - lower)


@given(size=_sizes, sz_decimals=_scales)
@settings(max_examples=500, deadline=None)
def test_round_size_never_goes_up(size: Decimal, sz_decimals: int) -> None:
    try:
        result = round_size(size, sz_decimals)
    except ValidationFailed:
        return
    assert result <= size
    assert result > 0
    assert is_valid_size(result, sz_decimals) is True
    if is_valid_size(size, sz_decimals):
        assert result == size


_wide_prices = st.decimals(
    min_value=Decimal("0.00000001"),
    max_value=Decimal("2000000"),
    allow_nan=False,
    allow_infinity=False,
    places=8,
)
_PROBE = Decimal("1E-12")


def _round_or_none(price: Decimal, sz_decimals: int, direction: PriceDirection) -> Decimal | None:
    try:
        return round_price(price, sz_decimals, direction)
    except ValidationFailed:
        return None


def _nothing_valid_between(low: Decimal, high: Decimal, sz_decimals: int) -> None:
    """No valid price sits strictly between low and high.

    One probe just inside each end is enough: a valid price has at most six
    decimal places, so a 1e-12 probe cannot skip over one.
    """
    if high == low:
        return
    assert high > low
    below = high - _PROBE
    if below > low:
        snapped = _round_or_none(below, sz_decimals, PriceDirection.DOWN)
        if snapped is not None:
            assert snapped <= low or snapped >= high
    above = low + _PROBE
    if above < high:
        snapped_up = round_price(above, sz_decimals, PriceDirection.UP)
        assert snapped_up <= low or snapped_up >= high


@given(price=_wide_prices, sz_decimals=_scales)
@settings(max_examples=500, deadline=None)
def test_round_price_direction_stays_adjacent(price: Decimal, sz_decimals: int) -> None:
    down = _round_or_none(price, sz_decimals, PriceDirection.DOWN)
    up = round_price(price, sz_decimals, PriceDirection.UP)
    nearest = round_price(price, sz_decimals, PriceDirection.NEAREST)
    if down is not None:
        assert down <= price
        assert is_valid_price(down, sz_decimals) is True
        _nothing_valid_between(down, price, sz_decimals)
    assert up >= price
    assert is_valid_price(up, sz_decimals) is True
    _nothing_valid_between(price, up, sz_decimals)
    choices = [item for item in (down, up) if item is not None]
    assert nearest in choices
    assert is_valid_price(nearest, sz_decimals) is True
    assert all(abs(nearest - price) <= abs(choice - price) for choice in choices)


def test_nearest_tie_returns_the_lower_price() -> None:
    assert round_price(Decimal("1234.55"), 0, PriceDirection.NEAREST) == Decimal("1234.5")
    assert round_price(Decimal("100000.5"), 0, PriceDirection.NEAREST) == Decimal("100000")
    assert round_price(Decimal("97000.5"), 5, PriceDirection.NEAREST) == Decimal("97000")


def test_valid_price_is_unchanged_for_every_direction() -> None:
    samples = (
        (Decimal("1234.5"), 0),
        (Decimal("97001"), 5),
        (Decimal("123456"), 0),
        (Decimal("0.001234"), 0),
    )
    for price, sz_decimals in samples:
        assert is_valid_price(price, sz_decimals) is True
        for direction in PriceDirection:
            assert round_price(price, sz_decimals, direction) == price


@given(price=_wide_prices, sz_decimals=_scales)
@settings(max_examples=500, deadline=None)
def test_rounded_valid_price_is_unchanged(price: Decimal, sz_decimals: int) -> None:
    try:
        valid = round_price(price, sz_decimals, PriceDirection.DOWN)
    except ValidationFailed:
        return
    for direction in PriceDirection:
        assert round_price(valid, sz_decimals, direction) == valid


def test_round_size_rules() -> None:
    assert round_size(Decimal("1.001"), 3) == Decimal("1.001")
    assert round_size(Decimal("1.0009"), 3) == Decimal("1")
    assert round_size(Decimal("1.0009"), 3) <= Decimal("1.0009")
    with pytest.raises(ValidationFailed, match="zero"):
        round_size(Decimal("0.0001"), 3)
    with pytest.raises(ValidationFailed, match="positive"):
        round_size(Decimal("0"), 3)
    with pytest.raises(ValidationFailed, match="positive"):
        round_size(Decimal("-1"), 3)


def _valid_entry(name: str = "SOL") -> dict[str, object]:
    return {"name": name, "szDecimals": 2, "maxLeverage": 10}


def _assert_entry_rejected(universe: list[object], position: int, hidden: str) -> None:
    with pytest.raises(ValidationFailed) as caught:
        parse_universe({"universe": universe})
    message = str(caught.value)
    assert f"universe entry {position}" in message
    assert hidden not in message
    assert len(message) < 200


def test_duplicate_names_are_rejected() -> None:
    _assert_entry_rejected([_valid_entry(), _valid_entry()], 1, "SOL")


def test_non_object_entry_is_rejected() -> None:
    _assert_entry_rejected([_valid_entry(), "PAYLOAD-NOT-AN-OBJECT"], 1, "PAYLOAD-NOT-AN-OBJECT")


def test_missing_sz_decimals_is_rejected() -> None:
    _assert_entry_rejected([{"name": "SOL", "maxLeverage": 10}], 0, "maxLeverage")


def test_sz_decimals_above_six_is_rejected() -> None:
    entry = _valid_entry()
    entry["szDecimals"] = 7
    _assert_entry_rejected([entry], 0, "7")


@pytest.mark.parametrize("max_leverage", ["TEN-LEVERAGE", 1.5, True])
def test_max_leverage_must_be_a_whole_number(max_leverage: object) -> None:
    entry = _valid_entry()
    entry["maxLeverage"] = max_leverage
    _assert_entry_rejected([entry], 0, "TEN-LEVERAGE")


@pytest.mark.parametrize("name", [" SOL", "SOL ", "SOL\t"])
def test_name_with_spaces_is_rejected(name: str) -> None:
    _assert_entry_rejected([_valid_entry(name)], 0, name)


def test_empty_name_is_rejected() -> None:
    _assert_entry_rejected([_valid_entry("")], 0, "szDecimals")
    _assert_entry_rejected([_valid_entry("   ")], 0, "szDecimals")


def test_name_longer_than_128_is_rejected() -> None:
    long_name = "N" * 129
    _assert_entry_rejected([_valid_entry(long_name)], 0, long_name)
    parsed = parse_universe({"universe": [_valid_entry("N" * 128)]})
    assert parsed[0].instrument.venue_symbol == "N" * 128


@pytest.mark.parametrize("bad", [1.5, float("nan"), float("inf")])
def test_float_prices_and_sizes_are_rejected(bad: float) -> None:
    with pytest.raises(ValidationFailed, match="not a float"):
        is_valid_price(bad, 0)
    with pytest.raises(ValidationFailed, match="not a float"):
        is_valid_size(bad, 2)
    with pytest.raises(ValidationFailed, match="not a float"):
        round_price(bad, 0, PriceDirection.DOWN)
    with pytest.raises(ValidationFailed, match="not a float"):
        round_size(bad, 2)


@pytest.mark.parametrize("text", ["NaN", "Infinity", "-Infinity"])
def test_non_finite_decimal_strings_are_rejected(text: str) -> None:
    with pytest.raises(ValidationFailed, match="finite decimal"):
        is_valid_price(text, 0)
    with pytest.raises(ValidationFailed, match="finite decimal"):
        is_valid_size(text, 2)
    with pytest.raises(ValidationFailed, match="finite decimal"):
        round_price(text, 0, PriceDirection.DOWN)
    with pytest.raises(ValidationFailed, match="finite decimal"):
        round_size(text, 2)


@pytest.mark.parametrize("sz_decimals", [True, -1, 7, "0"])
def test_bad_sz_decimals_is_rejected(sz_decimals: object) -> None:
    with pytest.raises(ValidationFailed):
        is_valid_price(Decimal("1"), sz_decimals)
    with pytest.raises(ValidationFailed):
        is_valid_size(Decimal("1"), sz_decimals)
    with pytest.raises(ValidationFailed):
        round_price(Decimal("1"), sz_decimals, PriceDirection.DOWN)
    with pytest.raises(ValidationFailed):
        round_size(Decimal("1"), sz_decimals)


def test_invalid_direction_is_rejected() -> None:
    with pytest.raises(ValidationFailed, match="direction"):
        round_price(Decimal("1"), 0, "down")  # type: ignore[arg-type]


def _plain_decimal(number: Decimal) -> str:
    """Plain decimal text. Digit counts use this string, not the implementation."""
    text = format(number, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    if text in {"", "-0"}:
        return "0"
    return text


def reference_price_valid(price: Decimal, sz_decimals: int) -> bool:
    """Official rule, counted from the decimal's own text.

    Positive. An integer is always valid. Any other price needs at most 5
    significant figures and at most (6 - szDecimals) decimal places.
    """
    if price <= 0:
        return False
    text = _plain_decimal(price)
    if text.startswith("-"):
        return False
    if "." not in text:
        return True
    whole, frac = text.split(".")
    if len(frac) > 6 - sz_decimals:
        return False
    figures = (whole + frac).lstrip("0")
    return figures != "" and len(figures) <= 5


def _reference_candidates(price: Decimal, sz_decimals: int) -> list[Decimal]:
    found: list[Decimal] = []
    for places in range(0, (6 - sz_decimals) + 1):
        quantum = Decimal(1).scaleb(-places)
        found.append(price.quantize(quantum, rounding=ROUND_DOWN))
        found.append(price.quantize(quantum, rounding=ROUND_UP))
    exponent = price.adjusted()
    found.append(Decimal(10) ** exponent)
    found.append(Decimal(10) ** (exponent + 1))
    if exponent > -100:
        found.append(Decimal(10) ** (exponent - 1))
    return found


def reference_down(price: Decimal, sz_decimals: int) -> Decimal | None:
    """Largest generated valid price at or below the input, if one exists."""
    chosen: Decimal | None = None
    for candidate in _reference_candidates(price, sz_decimals):
        if candidate <= 0 or candidate > price:
            continue
        if not reference_price_valid(candidate, sz_decimals):
            continue
        if chosen is None or candidate > chosen:
            chosen = candidate
    return chosen


def reference_up(price: Decimal, sz_decimals: int) -> Decimal | None:
    """Smallest generated valid price at or above the input, if one exists."""
    chosen: Decimal | None = None
    for candidate in _reference_candidates(price, sz_decimals):
        if candidate < price:
            continue
        if not reference_price_valid(candidate, sz_decimals):
            continue
        if chosen is None or candidate < chosen:
            chosen = candidate
    return chosen


def reference_nearest(price: Decimal, sz_decimals: int) -> Decimal | None:
    """Closer of reference DOWN and UP. A tie uses the lower price."""
    down = reference_down(price, sz_decimals)
    up = reference_up(price, sz_decimals)
    if down is None:
        return up
    if up is None:
        return down
    if abs(price - down) <= abs(up - price):
        return down
    return up


def _rounded_or_none(price: Decimal, sz_decimals: int, direction: PriceDirection) -> Decimal | None:
    try:
        return round_price(price, sz_decimals, direction)
    except ValidationFailed:
        return None


_reference_prices = st.decimals(
    min_value=Decimal("0.00000001"),
    max_value=Decimal("2000000000"),
    allow_nan=False,
    allow_infinity=False,
    places=8,
)


@given(price=_reference_prices, sz_decimals=_scales)
@settings(max_examples=500, deadline=None)
def test_reference_price_rule_matches_implementation(price: Decimal, sz_decimals: int) -> None:
    assert is_valid_price(price, sz_decimals) is reference_price_valid(price, sz_decimals)
    down = _rounded_or_none(price, sz_decimals, PriceDirection.DOWN)
    up = _rounded_or_none(price, sz_decimals, PriceDirection.UP)
    nearest = _rounded_or_none(price, sz_decimals, PriceDirection.NEAREST)
    assert down == reference_down(price, sz_decimals)
    assert up == reference_up(price, sz_decimals)
    assert nearest == reference_nearest(price, sz_decimals)


def test_unit_scale_flag_examples() -> None:
    # A lowercase k followed by an uppercase letter. Each expectation is written by hand.
    expected = {
        "kPEPE": True,
        "kDOGS": True,
        "kpepe": False,
        "k": False,
        "KAS": False,
        "SOL": False,
        "PURR": False,
        "kK": True,
    }
    universe = [
        {"name": name, "szDecimals": 2, "maxLeverage": 3, "marginTableId": 3}
        for name in expected
    ]
    parsed = {item.instrument.venue_symbol: item for item in parse_universe({"universe": universe})}
    assert parsed["kPEPE"].unit_scale_unverified is True
    assert parsed["kDOGS"].unit_scale_unverified is True
    assert parsed["kpepe"].unit_scale_unverified is False
    assert parsed["k"].unit_scale_unverified is False
    assert parsed["KAS"].unit_scale_unverified is False
    assert parsed["SOL"].unit_scale_unverified is False
    assert parsed["PURR"].unit_scale_unverified is False
    assert parsed["kK"].unit_scale_unverified is True


def test_parse_universe_only_raises_validation_failed() -> None:
    huge = "H" * 10000
    entries: list[object] = [
        None,
        1,
        1.5,
        ["nested", ["list"]],
        huge,
        {},
        {"name": huge},
        {"maxLeverage": 10},
        {"name": "SOL", "maxLeverage": 10},
    ]
    for entry in entries:
        with pytest.raises(ValidationFailed):
            parse_universe({"universe": [entry]})
    with pytest.raises(ValidationFailed):
        parse_universe({"universe": entries})


def test_margin_table_id_is_absent_or_an_int() -> None:
    missing = parse_universe({"universe": [{"name": "SOL", "szDecimals": 2, "maxLeverage": 10}]})
    assert missing[0].margin_table_id is None
    present = parse_universe(
        {"universe": [{"name": "SOL", "szDecimals": 2, "maxLeverage": 10, "marginTableId": 10}]}
    )
    assert present[0].margin_table_id == 10
    assert isinstance(present[0].margin_table_id, int)


def test_zero_and_negative_prices_and_sizes_follow_the_rules() -> None:
    assert is_valid_price(Decimal("0"), 0) is False
    assert is_valid_price(Decimal("-2"), 0) is False
    assert is_valid_size(Decimal("0"), 2) is False
    assert is_valid_size(Decimal("-2"), 2) is False
    with pytest.raises(ValidationFailed, match="positive"):
        round_price(Decimal("0"), 0, PriceDirection.DOWN)
    with pytest.raises(ValidationFailed, match="positive"):
        round_price(Decimal("-1"), 0, PriceDirection.UP)
    with pytest.raises(ValidationFailed, match="positive"):
        round_size(Decimal("0"), 2)
    with pytest.raises(ValidationFailed, match="positive"):
        round_size(Decimal("-1"), 2)


@pytest.mark.parametrize(
    ("bps", "is_buy", "expected"),
    [
        (1, True, Decimal("46032")),
        (1, False, Decimal("46023")),
        (100, True, Decimal("46487")),
        (100, False, Decimal("45568")),
        (1000, True, Decimal("50630")),
        (1000, False, Decimal("41425")),
    ],
)
def test_slippage_limit_price_for_btc_mids(bps: int, is_buy: bool, expected: Decimal) -> None:
    price = slippage_limit_price(Decimal("46027.5"), bps, is_buy, 5)
    assert price == expected
    exact = Decimal("46027.5") * (
        Decimal(1) + Decimal(bps) / Decimal(10000)
        if is_buy
        else Decimal(1) - Decimal(bps) / Decimal(10000)
    )
    if is_buy:
        assert price <= exact
    else:
        assert price >= exact


@given(
    mid=st.decimals(
        min_value=Decimal("0.01"),
        max_value=Decimal("1000000"),
        allow_nan=False,
        allow_infinity=False,
        places=6,
    ),
    bps=st.integers(min_value=1, max_value=1000),
    sz_decimals=st.integers(min_value=0, max_value=6),
    is_buy=st.booleans(),
)
@settings(max_examples=400, deadline=None)
def test_slippage_limit_price_never_loosens_the_cap(
    mid: Decimal,
    bps: int,
    sz_decimals: int,
    is_buy: bool,
) -> None:
    try:
        price = slippage_limit_price(mid, bps, is_buy, sz_decimals)
    except ValidationFailed:
        return
    slip = Decimal(bps) / Decimal(10000)
    exact = mid * (Decimal(1) + slip) if is_buy else mid * (Decimal(1) - slip)
    assert price > 0
    assert is_valid_price(price, sz_decimals)
    if is_buy:
        assert price <= exact
    else:
        assert price >= exact


@pytest.mark.parametrize("bps", [None, 0, -1])
def test_slippage_limit_price_refuses_bad_bps(bps: object) -> None:
    with pytest.raises(ValidationFailed):
        slippage_limit_price(Decimal("46027.5"), bps, True, 5)
