"""Parsers for recorded Hyperliquid testnet account responses. No network."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from pluri_api.domain.errors import ValidationFailed
from pluri_api.exchanges.hyperliquid.account import (
    AccountMode,
    BookSide,
    LeverageType,
    PositionDirection,
    VenueOrderState,
    agent_seconds_left,
    parse_account_abstraction,
    parse_extra_agents,
    parse_fills,
    parse_funding,
    parse_historical_orders,
    parse_open_orders,
    parse_order_status,
    parse_perp_state,
    parse_rate_limit,
    parse_spot_balances,
    parse_sub_accounts,
    parse_user_fee_rates,
    unified_equity_usdc,
)

FIXTURE_DIR = Path(__file__).resolve().parents[2] / "fixtures" / "hyperliquid" / "testnet_account"
# portfolio.json and manifest.json are not account payloads these parsers own.
_HISTORICAL = json.loads((FIXTURE_DIR / "historicalOrders.json").read_text(encoding="utf-8"))
_SECRET = "pluri-secret-marker"


def _load(name: str) -> object:
    return json.loads((FIXTURE_DIR / name).read_text(encoding="utf-8"))


def _utc_ms(millis: int) -> datetime:
    return datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=millis)


def _frontend_order() -> dict[str, object]:
    raw = _load("frontendOpenOrders.json")
    assert isinstance(raw, list)
    return json.loads(json.dumps(raw[0]))


def _status_with(status: str, **order_fields: object) -> dict[str, object]:
    raw = _load("orderStatus_open_oid.json")
    assert isinstance(raw, dict)
    cloned = json.loads(json.dumps(raw))
    cloned["order"]["status"] = status
    for key, value in order_fields.items():
        cloned["order"]["order"][key] = value
    return cloned


def _history_with(status: str, **order_fields: object) -> dict[str, object]:
    cloned = json.loads(json.dumps(_HISTORICAL[-1]))
    cloned["status"] = status
    for key, value in order_fields.items():
        cloned["order"][key] = value
    return cloned


def test_recorded_unified_equity_is_the_usdc_total_not_the_perps_view() -> None:
    mode = parse_account_abstraction(_load("userAbstraction.json"))
    assert mode is AccountMode.UNIFIED
    spot = parse_spot_balances(_load("spotClearinghouseState.json"))
    usdc = spot.balances[0]
    assert usdc.coin == "USDC"
    assert usdc.token_index == 0
    assert usdc.total == Decimal("998.962361")
    assert usdc.hold == Decimal("1.891702")
    assert usdc.entry_ntl == Decimal("0")
    assert spot.available_after_maintenance == ((0, Decimal("998.783888")),)
    assert spot.amount_for(0) == Decimal("998.783888")
    assert spot.amount_for(1) is None
    equity = unified_equity_usdc(spot, mode)
    assert equity == usdc.total
    assert equity != usdc.total - usdc.hold

    perp = parse_perp_state(_load("clearinghouseState.json"))
    assert perp.perps_account_value == Decimal("1.877641")
    assert perp.perps_account_value != equity
    assert perp.margin_summary.account_value == perp.perps_account_value
    assert len(perp.positions) == 1
    position = perp.positions[0]
    assert position.coin == "ETH"
    assert position.szi == Decimal("0.0062")
    assert position.side is PositionDirection.LONG
    assert position.size == Decimal("0.0062")
    assert position.entry_price == Decimal("1442.5")
    assert position.leverage_mode is LeverageType.CROSS
    assert position.leverage_value == 20
    assert position.max_leverage == 25
    assert position.liquidation_price is None
    assert position.cum_funding_paid.all_time == Decimal("0.000111")
    assert position.cum_funding_paid.since_open == Decimal("0.000111")
    assert position.cum_funding_paid.since_change == Decimal("0.000111")
    assert perp.time.tzinfo is not None


def test_recorded_open_order_fills_funding_fees_and_limits() -> None:
    orders = parse_open_orders(_load("frontendOpenOrders.json"))
    assert len(orders) == 1
    order = orders[0]
    assert order.coin == "BTC"
    assert order.side is BookSide.BUY
    assert order.limit_price == Decimal("36646.0")
    assert order.remaining_size == Decimal("0.00054")
    assert order.original_size == Decimal("0.00054")
    assert order.oid == 67322170136
    assert order.cloid is None
    assert order.order_type == "Limit"
    assert order.tif == "Gtc"
    assert order.is_trigger is False
    assert order.reduce_only is False
    assert order.timestamp == _utc_ms(1797511747392)

    thin = _load("openOrders.json")
    assert isinstance(thin, list)
    assert {"cloid", "tif", "orderType", "reduceOnly"}.isdisjoint(thin[0])
    with pytest.raises(ValidationFailed) as missing:
        parse_open_orders(thin)
    assert str(missing.value) == "frontendOpenOrders[0].orderType: missing"

    fills = parse_fills(_load("userFills.json"))
    assert [fill.tid for fill in fills] == [618673142567580, 524264102083411]
    assert fills[0].is_taker is True
    assert fills[1].is_taker is True
    assert fills[0].fee == Decimal("0.004931")
    assert fills[1].fee == Decimal("0.008957")
    assert fills[0].direction == "Close Long"
    assert fills[1].direction == "Open Long"
    assert fills[0].side is BookSide.SELL
    assert fills[1].side is BookSide.BUY
    by_time = parse_fills(_load("userFillsByTime.json"))
    assert [fill.tid for fill in by_time] == [524264102083411, 618673142567580]
    assert by_time[0] == fills[1]
    assert by_time[1] == fills[0]

    funding = parse_funding(_load("userFunding.json"))
    assert len(funding) == 1
    assert funding[0].amount_received == Decimal("-0.000111")
    assert funding[0].coin == "ETH"
    assert funding[0].szi == Decimal("0.0062")
    assert funding[0].funding_rate == Decimal("0.0000125")
    assert funding[0].n_samples is None

    limit = parse_rate_limit(_load("userRateLimit.json"))
    assert limit.requests_used == 13
    assert limit.requests_cap == 10030
    assert limit.requests_surplus == 0
    assert limit.cum_volume == Decimal("30.85")

    fees = parse_user_fee_rates(_load("userFees.json"))
    assert fees.taker == Decimal("0.00045")
    assert fees.maker == Decimal("0.00015")
    assert fees.spot_taker == Decimal("0.0007")
    assert fees.spot_maker == Decimal("0.0004")


def test_recorded_order_status_and_grouped_history() -> None:
    unknown = parse_order_status(_load("orderStatus_unknown_oid.json"))
    assert unknown.state is VenueOrderState.UNKNOWN_OID
    assert unknown.raw_status is None
    assert unknown.order is None
    assert unknown.filled_size is None

    opened = parse_order_status(_load("orderStatus_open_oid.json"))
    assert opened.state is VenueOrderState.OPEN
    assert opened.order is not None
    assert opened.order.cloid is None
    assert opened.filled_size == Decimal("0")

    canceled = parse_order_status(_load("orderStatus_canceled_oid.json"))
    assert canceled.state is VenueOrderState.CANCELED
    assert canceled.raw_status == "canceled"
    assert canceled.order is not None
    assert canceled.order.coin == "BTC"
    assert canceled.order.side is BookSide.BUY
    assert canceled.filled_size == Decimal("0")

    rejected = parse_order_status(_load("orderStatus_rejected_oid.json"))
    assert rejected.state is VenueOrderState.REJECTED
    assert rejected.raw_status == "minTradeNtlRejected"
    assert rejected.order is not None
    assert rejected.order.coin == "ETH"
    assert rejected.order.side is BookSide.SELL
    assert rejected.order.order_type == "Market"
    assert rejected.order.tif == "FrontendMarket"

    sell = parse_order_status(_load("orderStatus_filled_1.json"))
    buy = parse_order_status(_load("orderStatus_filled_2.json"))
    assert sell.state is VenueOrderState.FILLED
    assert buy.state is VenueOrderState.FILLED
    assert sell.filled_size == Decimal("0.0076")
    assert buy.filled_size == Decimal("0.0138")
    assert sell.order is not None and sell.order.order_type == "Market"
    assert sell.order.tif == "FrontendMarket"

    grouped = parse_historical_orders(_HISTORICAL)
    assert [row.order.oid for row in grouped if row.order is not None] == [
        67322215478,
        67322206846,
        67322194505,
        67322170136,
        67322159675,
        67322156764,
    ]
    assert [row.state for row in grouped] == [
        VenueOrderState.FILLED,
        VenueOrderState.REJECTED,
        VenueOrderState.FILLED,
        VenueOrderState.OPEN,
        VenueOrderState.CANCELED,
        VenueOrderState.CANCELED,
    ]
    by_oid = {row.order.oid: row for row in grouped if row.order is not None}
    assert by_oid[67322215478].order is not None
    assert by_oid[67322215478].order.coin == "ETH"
    assert by_oid[67322194505].order is not None
    assert by_oid[67322194505].order.coin == "ETH"
    assert by_oid[67322206846].state is VenueOrderState.REJECTED
    assert by_oid[67322206846].raw_status == "minTradeNtlRejected"
    assert by_oid[67322215478].raw_status == "filled"
    assert by_oid[67322170136].state is VenueOrderState.OPEN
    assert by_oid[67322170136].raw_status == "open"
    assert by_oid[67322159675].state is VenueOrderState.CANCELED
    assert by_oid[67322159675].raw_status == "canceled"
    assert by_oid[67322156764].state is VenueOrderState.CANCELED
    assert parse_historical_orders(list(reversed(_HISTORICAL))) == grouped


def test_recorded_agent_expires_about_ninety_days_after_the_capture_day() -> None:
    agents = parse_extra_agents(_load("extraAgents.json"))
    assert len(agents) == 1
    agent = agents[0]
    raw = _load("extraAgents.json")
    assert isinstance(raw, list)
    assert agent.address == str(raw[0]["address"]).lower()
    assert agent.name == raw[0]["name"]
    assert isinstance(raw[0]["validUntil"], int)
    assert agent.valid_until == _utc_ms(raw[0]["validUntil"])
    anchor = datetime(2026, 12, 17, tzinfo=UTC)
    remaining = agent.valid_until - anchor
    assert timedelta(days=89) < remaining < timedelta(days=91)
    assert agent_seconds_left(agent, anchor) == remaining.total_seconds() // 1


def test_empty_sub_accounts() -> None:
    assert parse_sub_accounts(_load("subAccounts.json")) == []
    assert parse_sub_accounts([]) == []


@given(indexes=st.permutations(list(range(len(_HISTORICAL)))))
@settings(max_examples=100, deadline=None)
def test_shuffling_historical_rows_does_not_change_the_grouped_result(
    indexes: tuple[int, ...],
) -> None:
    shuffled = [_HISTORICAL[index] for index in indexes]
    assert parse_historical_orders(shuffled) == parse_historical_orders(_HISTORICAL)


def test_rejections_name_the_path_and_do_not_echo_the_payload() -> None:
    perp = _load("clearinghouseState.json")
    assert isinstance(perp, dict)
    perp["assetPositions"][0]["position"]["szi"] = _SECRET
    with pytest.raises(ValidationFailed) as caught:
        parse_perp_state(perp)
    assert str(caught.value) == "assetPositions[0].position.szi: expected a decimal string"
    assert _SECRET not in str(caught.value)

    perp = _load("clearinghouseState.json")
    assert isinstance(perp, dict)
    perp["assetPositions"][0]["position"]["szi"] = 0.0062
    with pytest.raises(ValidationFailed) as caught:
        parse_perp_state(perp)
    assert str(caught.value) == "assetPositions[0].position.szi: expected a decimal string"

    perp = _load("clearinghouseState.json")
    assert isinstance(perp, dict)
    del perp["assetPositions"][0]["position"]["szi"]
    with pytest.raises(ValidationFailed) as caught:
        parse_perp_state(perp)
    assert str(caught.value) == "assetPositions[0].position.szi: missing"

    perp = _load("clearinghouseState.json")
    assert isinstance(perp, dict)
    perp["assetPositions"][0]["position"]["leverage"]["value"] = True
    with pytest.raises(ValidationFailed) as caught:
        parse_perp_state(perp)
    assert str(caught.value) == "assetPositions[0].position.leverage.value: expected an integer"

    perp = _load("clearinghouseState.json")
    assert isinstance(perp, dict)
    perp["assetPositions"][0]["position"]["leverage"]["type"] = _SECRET
    with pytest.raises(ValidationFailed) as caught:
        parse_perp_state(perp)
    assert str(caught.value) == (
        "assetPositions[0].position.leverage.type: leverage type is not supported yet"
    )
    assert _SECRET not in str(caught.value)

    with pytest.raises(ValidationFailed) as caught:
        parse_account_abstraction(_SECRET)
    assert str(caught.value) == "account mode is not supported yet"
    assert _SECRET not in str(caught.value)
    with pytest.raises(ValidationFailed) as caught:
        parse_account_abstraction(1)
    assert str(caught.value) == "account mode is not supported yet"

    spot = _load("spotClearinghouseState.json")
    assert isinstance(spot, dict)
    spot["balances"].append(
        {"coin": _SECRET, "token": 1, "total": "1.5", "hold": "0", "entryNtl": "0"}
    )
    with pytest.raises(ValidationFailed) as caught:
        unified_equity_usdc(parse_spot_balances(spot), AccountMode.UNIFIED)
    assert str(caught.value) == (
        "spotClearinghouseState.balances[1]: a non-USDC balance is not supported yet"
    )
    assert _SECRET not in str(caught.value)
    assert "1.5" not in str(caught.value)

    opened = _load("frontendOpenOrders.json")
    assert isinstance(opened, list)
    opened[0]["side"] = _SECRET
    with pytest.raises(ValidationFailed) as caught:
        parse_open_orders(opened)
    assert str(caught.value) == "frontendOpenOrders[0].side: expected side B or A"
    assert _SECRET not in str(caught.value)

    status = _load("orderStatus_open_oid.json")
    assert isinstance(status, dict)
    status["order"]["status"] = _SECRET
    unknown_status = parse_order_status(status)
    assert unknown_status.state is VenueOrderState.OTHER
    assert unknown_status.raw_status == _SECRET

    first = _HISTORICAL[0]
    second = json.loads(json.dumps(_HISTORICAL[1]))
    second["status"] = "canceled"
    second["statusTimestamp"] = first["statusTimestamp"]
    second["order"]["oid"] = first["order"]["oid"]
    second["order"]["triggerCondition"] = _SECRET
    with pytest.raises(ValidationFailed) as caught:
        parse_historical_orders([first, second])
    assert str(caught.value) == (
        "historicalOrders: two terminal statuses for one order share a timestamp"
    )
    assert _SECRET not in str(caught.value)

    fill = json.loads(json.dumps(_load("userFills.json")))
    assert isinstance(fill, list)
    twin = json.loads(json.dumps(fill[0]))
    twin["px"] = "1.0"
    twin["dir"] = _SECRET
    with pytest.raises(ValidationFailed) as caught:
        parse_fills([fill[0], twin])
    assert str(caught.value) == "fills[1].tid: one trade id appears twice with different content"
    assert _SECRET not in str(caught.value)
    assert "1.0" not in str(caught.value)

    with pytest.raises(ValidationFailed) as caught:
        parse_sub_accounts([{"name": _SECRET}])
    assert str(caught.value) == "sub-accounts are not supported yet"
    assert _SECRET not in str(caught.value)


def test_rules_the_recording_does_not_cover_by_itself() -> None:
    spot = _load("spotClearinghouseState.json")
    assert isinstance(spot, dict)
    spot["balances"].append(
        {"coin": "BTC", "token": 1, "total": "0", "hold": "0", "entryNtl": "0"}
    )
    parsed = parse_spot_balances(spot)
    assert unified_equity_usdc(parsed, AccountMode.UNIFIED) == Decimal("998.962361")

    perp = _load("clearinghouseState.json")
    assert isinstance(perp, dict)
    zero = json.loads(json.dumps(perp["assetPositions"][0]))
    zero["position"]["szi"] = "0"
    zero["position"]["coin"] = "BTC"
    perp["assetPositions"].insert(0, zero)
    assert len(parse_perp_state(perp).positions) == 1
    assert parse_perp_state(perp).positions[0].coin == "ETH"

    perp = _load("clearinghouseState.json")
    assert isinstance(perp, dict)
    perp["assetPositions"][0]["position"]["szi"] = "-0.0062"
    perp["assetPositions"][0]["position"]["leverage"] = {
        "type": "isolated",
        "value": 3,
        "rawUsd": _SECRET,
    }
    short = parse_perp_state(perp).positions[0]
    assert short.side is PositionDirection.SHORT
    assert short.size == Decimal("0.0062")
    assert short.leverage_mode is LeverageType.ISOLATED
    assert short.leverage_value == 3
    assert _SECRET not in repr(short)

    status = _load("orderStatus_open_oid.json")
    assert isinstance(status, dict)
    status["order"]["order"]["sz"] = "0.00020"
    partial = parse_order_status(status)
    assert partial.state is VenueOrderState.PARTIALLY_FILLED
    assert partial.filled_size == Decimal("0.00034")

    opened = _load("frontendOpenOrders.json")
    assert isinstance(opened, list)
    opened[0]["isTrigger"] = True
    opened[0]["triggerPx"] = "10"
    kept = parse_open_orders(opened)
    assert len(kept) == 1
    assert kept[0].is_trigger is True
    assert kept[0].trigger_px == Decimal("10")

    fills = _load("userFills.json")
    assert isinstance(fills, list)
    fills[0]["fee"] = "-0.01"
    assert parse_fills(fills)[0].fee == Decimal("-0.01")
    assert len(parse_fills([fills[1], json.loads(json.dumps(fills[1]))])) == 1


@pytest.mark.parametrize("text", ["NaN", "Infinity", "-Infinity", "sNaN"])
def test_non_finite_decimal_strings_are_rejected(text: str) -> None:
    perp = _load("clearinghouseState.json")
    assert isinstance(perp, dict)
    perp["assetPositions"][0]["position"]["szi"] = text
    with pytest.raises(ValidationFailed) as caught:
        parse_perp_state(perp)
    assert str(caught.value) == "assetPositions[0].position.szi: expected a decimal string"
    assert text not in str(caught.value)


@pytest.mark.parametrize(
    ("raw_status", "state"),
    [
        ("iocCancelRejected", VenueOrderState.REJECTED),
        ("marginCanceled", VenueOrderState.CANCELED),
        ("siblingFilledCanceled", VenueOrderState.CANCELED),
        ("scheduledCancel", VenueOrderState.CANCELED),
        ("reduceOnlyRejected", VenueOrderState.REJECTED),
        ("triggered", VenueOrderState.OTHER),
        ("someFutureStatus", VenueOrderState.OTHER),
    ],
)
def test_status_strings_map_the_same_way_on_both_parsers(
    raw_status: str,
    state: VenueOrderState,
) -> None:
    parsed = parse_order_status(_status_with(raw_status))
    assert parsed.state is state
    assert parsed.raw_status == raw_status
    grouped = parse_historical_orders([_history_with(raw_status)])
    assert len(grouped) == 1
    assert grouped[0].state is state
    assert grouped[0].raw_status == raw_status


def test_filled_with_remaining_size_is_unresolved() -> None:
    parsed = parse_order_status(_status_with("filled", sz="0.00020"))
    assert parsed.state is VenueOrderState.OTHER
    assert parsed.raw_status == "filled"
    assert parsed.filled_size == Decimal("0.00034")
    grouped = parse_historical_orders([_history_with("filled", sz="0.00020")])
    assert grouped[0].state is VenueOrderState.OTHER
    assert grouped[0].raw_status == "filled"
    assert grouped[0].filled_size == Decimal("0.00034")


def test_canceled_and_rejected_keep_a_partial_fill() -> None:
    canceled = parse_order_status(_status_with("marginCanceled", sz="0.00020"))
    rejected = parse_order_status(_status_with("reduceOnlyRejected", sz="0.00020"))
    assert canceled.state is VenueOrderState.CANCELED
    assert rejected.state is VenueOrderState.REJECTED
    assert canceled.filled_size == Decimal("0.00034")
    assert rejected.filled_size == Decimal("0.00034")
    assert canceled.raw_status == "marginCanceled"
    assert rejected.raw_status == "reduceOnlyRejected"


def test_margin_cancel_beats_an_open_row_for_the_same_order() -> None:
    live = _history_with("open")
    canceled = _history_with("marginCanceled")
    canceled["order"]["oid"] = live["order"]["oid"]
    canceled["statusTimestamp"] = live["statusTimestamp"]
    forward = parse_historical_orders([live, canceled])
    backward = parse_historical_orders([canceled, live])
    assert forward == backward
    assert len(forward) == 1
    assert forward[0].state is VenueOrderState.CANCELED
    assert forward[0].raw_status == "marginCanceled"


def test_open_with_no_remaining_size_still_raises() -> None:
    with pytest.raises(ValidationFailed) as caught:
        parse_order_status(_status_with("open", sz="0"))
    assert str(caught.value) == "orderStatus.order.status: open order has no remaining size"


@pytest.mark.parametrize(
    ("field", "message"),
    [
        ("limitPx", "frontendOpenOrders[0].limitPx: expected a non-negative decimal"),
        ("triggerPx", "frontendOpenOrders[0].triggerPx: expected a non-negative decimal"),
        ("sz", "frontendOpenOrders[0].sz: expected a non-negative decimal"),
        ("origSz", "frontendOpenOrders[0].origSz: expected a non-negative decimal"),
    ],
)
def test_negative_order_amounts_are_rejected(field: str, message: str) -> None:
    order = _frontend_order()
    order[field] = "-1"
    if field == "origSz":
        order["sz"] = "0"
    with pytest.raises(ValidationFailed) as caught:
        parse_open_orders([order])
    assert str(caught.value) == message


def test_remaining_size_cannot_exceed_the_original_or_be_zero_on_an_open_order() -> None:
    too_large = _frontend_order()
    too_large["sz"] = "2"
    too_large["origSz"] = "1"
    with pytest.raises(ValidationFailed) as caught:
        parse_open_orders([too_large])
    assert str(caught.value) == (
        "frontendOpenOrders[0].sz: remaining size is above the original size"
    )

    empty = _frontend_order()
    empty["sz"] = "0"
    with pytest.raises(ValidationFailed) as caught:
        parse_open_orders([empty])
    assert str(caught.value) == "frontendOpenOrders[0].sz: expected a positive remaining size"

    status = _status_with("filled", limitPx="-1")
    with pytest.raises(ValidationFailed) as caught:
        parse_order_status(status)
    assert str(caught.value) == "orderStatus.order.order.limitPx: expected a non-negative decimal"

    row = _history_with("filled", limitPx="-1")
    with pytest.raises(ValidationFailed) as caught:
        parse_historical_orders([row])
    assert str(caught.value) == "historicalOrders[0].order.limitPx: expected a non-negative decimal"


def test_ids_counts_and_leverage_reject_values_below_their_minimum() -> None:
    order = _frontend_order()
    order["oid"] = -1
    with pytest.raises(ValidationFailed) as caught:
        parse_open_orders([order])
    assert str(caught.value) == "frontendOpenOrders[0].oid: expected an integer of at least 0"
    order["oid"] = 0
    assert parse_open_orders([order])[0].oid == 0

    fills = _load("userFills.json")
    assert isinstance(fills, list)
    fills[0]["tid"] = -1
    with pytest.raises(ValidationFailed) as caught:
        parse_fills(fills)
    assert str(caught.value) == "fills[0].tid: expected an integer of at least 0"
    fills[0]["tid"] = 1
    fills[0]["twapId"] = -1
    with pytest.raises(ValidationFailed) as caught:
        parse_fills(fills)
    assert str(caught.value) == "fills[0].twapId: expected an integer of at least 0"

    spot = _load("spotClearinghouseState.json")
    assert isinstance(spot, dict)
    spot["balances"][0]["token"] = -1
    with pytest.raises(ValidationFailed) as caught:
        parse_spot_balances(spot)
    assert str(caught.value) == (
        "spotClearinghouseState.balances[0].token: expected an integer of at least 0"
    )

    funding = _load("userFunding.json")
    assert isinstance(funding, list)
    funding[0]["delta"]["nSamples"] = -1
    with pytest.raises(ValidationFailed) as caught:
        parse_funding(funding)
    assert str(caught.value) == "userFunding[0].delta.nSamples: expected an integer of at least 0"

    limit = _load("userRateLimit.json")
    assert isinstance(limit, dict)
    for field in ("nRequestsUsed", "nRequestsCap", "nRequestsSurplus"):
        payload = json.loads(json.dumps(limit))
        payload[field] = -1
        with pytest.raises(ValidationFailed) as caught:
            parse_rate_limit(payload)
        assert str(caught.value) == f"userRateLimit.{field}: expected an integer of at least 0"

    perp = _load("clearinghouseState.json")
    assert isinstance(perp, dict)
    perp["assetPositions"][0]["position"]["leverage"]["value"] = 0
    with pytest.raises(ValidationFailed) as caught:
        parse_perp_state(perp)
    assert str(caught.value) == (
        "assetPositions[0].position.leverage.value: expected an integer of at least 1"
    )
    perp = _load("clearinghouseState.json")
    assert isinstance(perp, dict)
    perp["assetPositions"][0]["position"]["maxLeverage"] = 0
    with pytest.raises(ValidationFailed) as caught:
        parse_perp_state(perp)
    assert str(caught.value) == (
        "assetPositions[0].position.maxLeverage: expected an integer of at least 1"
    )


def test_zero_size_position_with_a_bad_leverage_type_raises() -> None:
    perp = _load("clearinghouseState.json")
    assert isinstance(perp, dict)
    perp["assetPositions"][0]["position"]["szi"] = "0"
    perp["assetPositions"][0]["position"]["leverage"]["type"] = _SECRET
    with pytest.raises(ValidationFailed) as caught:
        parse_perp_state(perp)
    assert str(caught.value) == (
        "assetPositions[0].position.leverage.type: leverage type is not supported yet"
    )
    assert _SECRET not in str(caught.value)
