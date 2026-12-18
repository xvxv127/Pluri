"""Exchange response parsers. No network."""

import json
from decimal import Decimal
from pathlib import Path

import pytest

from pluri_api.domain.errors import UnknownOutcome
from pluri_api.exchanges.hyperliquid.exchange_responses import (
    Error,
    Filled,
    Resting,
    Success,
    Waiting,
    parse_cancel_response,
    parse_order_response,
)


def _order(statuses: list[object]) -> dict[str, object]:
    return {"status": "ok", "response": {"type": "order", "data": {"statuses": statuses}}}


def _cancel(statuses: list[object]) -> dict[str, object]:
    return {"status": "ok", "response": {"type": "cancel", "data": {"statuses": statuses}}}


_REPLIES = Path(__file__).resolve().parents[2] / "fixtures" / "hyperliquid" / "exchange_replies"


def _reply(name: str) -> object:
    return json.loads((_REPLIES / name).read_text(encoding="utf-8"))


def test_resting_order() -> None:
    cloid = "0x" + "ab" * 16
    outcomes = parse_order_response(_order([{"resting": {"oid": 11, "cloid": cloid}}]), 1)
    assert outcomes == [Resting(11, cloid)]


def test_filled_order_reads_decimals_from_strings() -> None:
    raw = _order([{"filled": {"oid": 12, "totalSz": "0.010", "avgPx": "100.5"}}])
    outcomes = parse_order_response(raw, 1)
    assert outcomes == [Filled(12, Decimal("0.010"), Decimal("100.5"), None)]


def test_order_error_is_limited_and_redacted() -> None:
    address = "0x" + "cd" * 20
    raw = _order([{"error": "bad " + address + "\n" + ("x" * 250)}])
    outcomes = parse_order_response(raw, 1)
    assert isinstance(outcomes[0], Error)
    assert address not in outcomes[0].message
    assert "0x..." in outcomes[0].message
    assert "\n" not in outcomes[0].message
    assert len(outcomes[0].message) <= 200


def test_waiting_for_fill() -> None:
    assert parse_order_response(_order(["waitingForFill"]), 1) == [Waiting()]


def test_cancel_success_and_error() -> None:
    assert parse_cancel_response(_cancel(["success"]), 1) == [Success()]
    outcomes = parse_cancel_response(_cancel([{"error": "already canceled"}]), 1)
    assert outcomes == [Error("already canceled")]


def test_mixed_order_batch() -> None:
    raw = _order(
        [
            {"resting": {"oid": 1}},
            {"filled": {"oid": 2, "totalSz": "1", "avgPx": "2"}},
            {"error": "rejected"},
        ]
    )
    outcomes = parse_order_response(raw, 3)
    assert isinstance(outcomes[0], Resting)
    assert isinstance(outcomes[1], Filled)
    assert outcomes[2] == Error("rejected")


def test_wrong_count_is_unknown() -> None:
    with pytest.raises(UnknownOutcome):
        parse_order_response(_order([{"resting": {"oid": 1}}]), 2)
    with pytest.raises(UnknownOutcome):
        parse_cancel_response(_cancel(["success"]), 2)


def test_unknown_extra_key_is_unknown() -> None:
    with pytest.raises(UnknownOutcome):
        parse_order_response(_order([{"resting": {"oid": 1}, "extra": True}]), 1)
    with pytest.raises(UnknownOutcome):
        parse_order_response(_order([{"resting": {"oid": 1, "note": "x"}}]), 1)


def test_wrong_type_is_unknown() -> None:
    with pytest.raises(UnknownOutcome):
        parse_order_response(_order([{"filled": {"oid": 1, "totalSz": 1, "avgPx": "2"}}]), 1)
    with pytest.raises(UnknownOutcome):
        parse_cancel_response(_cancel([{"success": True}]), 1)
    with pytest.raises(UnknownOutcome):
        parse_order_response(["not", "an", "object"], 1)


def test_recorded_a_place_is_resting_with_the_manifest_client_id() -> None:
    manifest = json.loads((_REPLIES / "manifest.json").read_text(encoding="utf-8"))
    request = next(
        entry["request_body"]
        for entry in manifest["captures"]
        if entry["file"] == "A_place.json"
    )
    expected_cloid = request["orders"][0]["c"]
    outcomes = parse_order_response(_reply("A_place.json"), 1)
    assert len(outcomes) == 1
    outcome = outcomes[0]
    assert isinstance(outcome, Resting)
    assert outcome.oid == 67399602798
    assert outcome.cloid is not None
    assert outcome.cloid.lower() == expected_cloid.lower()


def test_recorded_b_place_is_a_minimum_value_error() -> None:
    outcomes = parse_order_response(_reply("B_place.json"), 1)
    assert len(outcomes) == 1
    assert isinstance(outcomes[0], Error)
    assert "minimum value" in outcomes[0].message


def test_recorded_c_place_is_an_immediate_match_error() -> None:
    outcomes = parse_order_response(_reply("C_place.json"), 1)
    assert len(outcomes) == 1
    assert isinstance(outcomes[0], Error)
    assert "immediately matched" in outcomes[0].message


def test_recorded_cancel_success_and_never_placed_errors() -> None:
    assert parse_cancel_response(_reply("A_cancel_cloid.json"), 1) == [Success()]
    for name in ("A_cancel_cloid_again.json", "D_sig_r.json", "D_sig_s.json"):
        outcomes = parse_cancel_response(_reply(name), 1)
        assert len(outcomes) == 1
        assert isinstance(outcomes[0], Error)
        assert "never placed" in outcomes[0].message
