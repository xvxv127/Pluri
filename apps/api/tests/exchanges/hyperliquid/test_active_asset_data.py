"""Parser for activeAssetData. Hand-built payloads, not recorded replies. No network."""

import pytest

from pluri_api.domain.errors import ValidationFailed
from pluri_api.exchanges.hyperliquid.account import LeverageType, parse_active_asset_data

# HAND-BUILT from the key names observed live on testnet 2026-12-19.
# Placeholder values only. Fake address 0x plus "11" * 20. Not a recorded reply.
_USER = "0x" + "11" * 20
_GOOD = {
    "availableToTrade": ["1", "1"],
    "coin": "BTC",
    "leverage": {"type": "cross", "value": 20},
    "markPx": "1",
    "maxTradeSzs": ["1", "1"],
    "user": _USER,
}


def test_parse_active_asset_data_reads_cross_leverage() -> None:
    parsed = parse_active_asset_data(_GOOD, "BTC")
    assert parsed.coin == "BTC"
    assert parsed.leverage_mode is LeverageType.CROSS
    assert parsed.leverage_value == 20


def test_parse_active_asset_data_ignores_extra_keys() -> None:
    payload = dict(_GOOD)
    payload["extra"] = "ignored"
    payload["leverage"] = {"type": "isolated", "value": 5, "rawUsd": "1"}
    parsed = parse_active_asset_data(payload, "BTC")
    assert parsed.leverage_mode is LeverageType.ISOLATED
    assert parsed.leverage_value == 5


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        {"coin": "BTC"},
        {**_GOOD, "coin": "ETH"},
        {**_GOOD, "leverage": "cross"},
        {**_GOOD, "leverage": {"type": "cross"}},
        {**_GOOD, "leverage": {"type": "CROSS", "value": 20}},
        {**_GOOD, "leverage": {"type": "cross", "value": 0}},
        {**_GOOD, "leverage": {"type": "cross", "value": True}},
        {**_GOOD, "leverage": {"type": "cross", "value": 20.0}},
        {**_GOOD, "leverage": {"type": "cross", "value": "20"}},
    ],
)
def test_parse_active_asset_data_rejects_bad_shapes(payload: object) -> None:
    with pytest.raises(ValidationFailed):
        parse_active_asset_data(payload, "BTC")
