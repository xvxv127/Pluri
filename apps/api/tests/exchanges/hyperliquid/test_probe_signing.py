"""Probe signing vectors and typed-data layouts. No network and no real key."""

from __future__ import annotations

import re
from pathlib import Path

from eth_account import Account
from eth_account.messages import encode_typed_data

from pluri_api.exchanges.hyperliquid.info_client import HyperliquidNetwork
from pluri_api.exchanges.hyperliquid.probe_signing import (
    APPROVE_AGENT_SIGN_TYPES,
    C_DEPOSIT_SIGN_TYPES,
    PRIMARY_APPROVE_AGENT,
    PRIMARY_C_DEPOSIT,
    PRIMARY_SEND_ASSET,
    PRIMARY_SPOT_SEND,
    PRIMARY_USD_CLASS,
    PRIMARY_USD_SEND,
    PRIMARY_WITHDRAW,
    SEND_ASSET_SIGN_TYPES,
    SPOT_TRANSFER_SIGN_TYPES,
    USD_CLASS_TRANSFER_SIGN_TYPES,
    USD_SEND_SIGN_TYPES,
    WITHDRAW_SIGN_TYPES,
    official_sdk_test_key,
    sign_approve_agent,
    sign_c_deposit,
    sign_probe_l1_action,
    sign_send_asset,
    sign_spot_send,
    sign_usd_class_transfer,
    sign_usd_send,
    sign_withdraw3,
    user_signed_payload,
    verify_official_vectors,
)
from pluri_api.exchanges.hyperliquid.signing import sign_l1_action

_OX64 = re.compile(r"(?i)(?<![0-9a-fA-F])0x[0-9a-fA-F]{64}(?![0-9a-fA-F])")
_PROBE_SIGNING = (
    Path(__file__).resolve().parents[3]
    / "src"
    / "pluri_api"
    / "exchanges"
    / "hyperliquid"
    / "probe_signing.py"
)
_PROBE_TEST = Path(__file__).resolve()
_VECTOR_DESTINATION = "0x5e9ee1089755c3435139848e47e6635505d5a13a"
_VECTOR_TIME = 1687816341423


def test_official_vectors_pass() -> None:
    assert verify_official_vectors() is True


def test_l1_dummy_testnet_vector_matches_official_sdk() -> None:
    # Official SDK tests/signing_test.py test_l1_action_signing_matches, testnet.
    key = official_sdk_test_key()
    action = {"type": "dummy", "num": 100_000_000_000}
    signed = sign_probe_l1_action(key, action, 0)
    engine = sign_l1_action(key, action, 0, HyperliquidNetwork.TESTNET)
    assert signed == engine
    assert signed["r"] == hex(
        int("542af61ef1f429707e3c76c5293c80d01f74ef853e34b76efffcb57e574f9510", 16)
    )
    assert signed["s"] == hex(
        int("17b8b32f086e8cdede991f1e2c529f5dd5297cbe8128500e00cbaf766204a613", 16)
    )
    assert signed["v"] == 28


def test_usd_send_vector_matches_official_sdk() -> None:
    # Official SDK tests/signing_test.py test_sign_usd_transfer_action.
    signed = sign_usd_send(
        official_sdk_test_key(),
        {"destination": _VECTOR_DESTINATION, "amount": "1", "time": _VECTOR_TIME},
    )
    assert signed["r"] == hex(
        int("637b37dd731507cdd24f46532ca8ba6eec616952c56218baeff04144e4a77073", 16)
    )
    assert signed["s"] == hex(
        int("11a6a24900e6e314136d2592e2f8d502cd89b7c15b198e1bee043c9589f9fad7", 16)
    )
    assert signed["v"] == 27


def test_withdraw3_vector_matches_official_sdk() -> None:
    # Official SDK tests/signing_test.py test_sign_withdraw_from_bridge_action.
    signed = sign_withdraw3(
        official_sdk_test_key(),
        {"destination": _VECTOR_DESTINATION, "amount": "1", "time": _VECTOR_TIME},
    )
    assert signed["r"] == hex(
        int("8363524c799e90ce9bc41022f7c39b4e9bdba786e5f9c72b20e43e1462c37cf9", 16)
    )
    assert signed["s"] == hex(
        int("58b1411a775938b83e29182e8ef74975f9054c8e97ebf5ec2dc8d51bfc893881", 16)
    )
    assert signed["v"] == 28


def test_user_signed_domain_matches_official_sdk() -> None:
    action = {
        "destination": _VECTOR_DESTINATION,
        "amount": "1",
        "time": _VECTOR_TIME,
        "signatureChainId": "0x66eee",
        "hyperliquidChain": "Testnet",
    }
    payload = user_signed_payload(PRIMARY_USD_SEND, USD_SEND_SIGN_TYPES, action)
    domain = payload["domain"]
    assert isinstance(domain, dict)
    assert domain["name"] == "HyperliquidSignTransaction"
    assert domain["version"] == "1"
    assert domain["chainId"] == int("0x66eee", 16)
    assert domain["verifyingContract"] == "0x0000000000000000000000000000000000000000"
    assert payload["primaryType"] == PRIMARY_USD_SEND


def test_typed_data_field_lists_match_official_sdk() -> None:
    # Field lists from official SDK hyperliquid/utils/signing.py.
    assert USD_SEND_SIGN_TYPES == [
        {"name": "hyperliquidChain", "type": "string"},
        {"name": "destination", "type": "string"},
        {"name": "amount", "type": "string"},
        {"name": "time", "type": "uint64"},
    ]
    assert SPOT_TRANSFER_SIGN_TYPES == [
        {"name": "hyperliquidChain", "type": "string"},
        {"name": "destination", "type": "string"},
        {"name": "token", "type": "string"},
        {"name": "amount", "type": "string"},
        {"name": "time", "type": "uint64"},
    ]
    assert WITHDRAW_SIGN_TYPES == [
        {"name": "hyperliquidChain", "type": "string"},
        {"name": "destination", "type": "string"},
        {"name": "amount", "type": "string"},
        {"name": "time", "type": "uint64"},
    ]
    assert USD_CLASS_TRANSFER_SIGN_TYPES == [
        {"name": "hyperliquidChain", "type": "string"},
        {"name": "amount", "type": "string"},
        {"name": "toPerp", "type": "bool"},
        {"name": "nonce", "type": "uint64"},
    ]
    assert SEND_ASSET_SIGN_TYPES == [
        {"name": "hyperliquidChain", "type": "string"},
        {"name": "destination", "type": "string"},
        {"name": "sourceDex", "type": "string"},
        {"name": "destinationDex", "type": "string"},
        {"name": "token", "type": "string"},
        {"name": "amount", "type": "string"},
        {"name": "fromSubAccount", "type": "string"},
        {"name": "nonce", "type": "uint64"},
    ]
    assert APPROVE_AGENT_SIGN_TYPES == [
        {"name": "hyperliquidChain", "type": "string"},
        {"name": "agentAddress", "type": "address"},
        {"name": "agentName", "type": "string"},
        {"name": "nonce", "type": "uint64"},
    ]
    assert PRIMARY_USD_SEND == "HyperliquidTransaction:UsdSend"
    assert PRIMARY_SPOT_SEND == "HyperliquidTransaction:SpotSend"
    assert PRIMARY_WITHDRAW == "HyperliquidTransaction:Withdraw"
    assert PRIMARY_USD_CLASS == "HyperliquidTransaction:UsdClassTransfer"
    assert PRIMARY_SEND_ASSET == "HyperliquidTransaction:SendAsset"
    assert PRIMARY_APPROVE_AGENT == "HyperliquidTransaction:ApproveAgent"


def test_c_deposit_field_list_follows_documented_action_fields() -> None:
    # Official SDK has no cDeposit types. Fields are the documented action
    # fields minus type and signatureChainId, matching the SpotSend example.
    assert C_DEPOSIT_SIGN_TYPES == [
        {"name": "hyperliquidChain", "type": "string"},
        {"name": "wei", "type": "uint64"},
        {"name": "nonce", "type": "uint64"},
    ]
    assert PRIMARY_C_DEPOSIT == "HyperliquidTransaction:CDeposit"


def test_user_signed_helpers_recover_the_vector_key() -> None:
    key = official_sdk_test_key()
    expected = Account.from_key(key).address.lower()
    destination = "0x" + ("11" * 20)
    agent = "0x" + ("22" * 20)
    cases = [
        (
            sign_spot_send,
            {
                "destination": destination,
                "amount": "0.01",
                "token": "USDC:1",
                "time": 1,
                "type": "spotSend",
            },
        ),
        (
            sign_usd_class_transfer,
            {"type": "usdClassTransfer", "amount": "1", "toPerp": False, "nonce": 1},
        ),
        (
            sign_send_asset,
            {
                "type": "sendAsset",
                "destination": destination,
                "sourceDex": "",
                "destinationDex": "",
                "token": "USDC:1",
                "amount": "0.01",
                "fromSubAccount": "",
                "nonce": 1,
            },
        ),
        (
            sign_approve_agent,
            {
                "type": "approveAgent",
                "agentAddress": agent,
                "agentName": "",
                "nonce": 1,
            },
        ),
        (sign_c_deposit, {"type": "cDeposit", "wei": 1, "nonce": 1}),
    ]
    for signer, action in cases:
        working = dict(action)
        signed = signer(key, working)
        assert set(signed) == {"r", "s", "v"}
        types = {
            sign_spot_send: (PRIMARY_SPOT_SEND, SPOT_TRANSFER_SIGN_TYPES),
            sign_usd_class_transfer: (PRIMARY_USD_CLASS, USD_CLASS_TRANSFER_SIGN_TYPES),
            sign_send_asset: (PRIMARY_SEND_ASSET, SEND_ASSET_SIGN_TYPES),
            sign_approve_agent: (PRIMARY_APPROVE_AGENT, APPROVE_AGENT_SIGN_TYPES),
            sign_c_deposit: (PRIMARY_C_DEPOSIT, C_DEPOSIT_SIGN_TYPES),
        }
        primary, field_list = types[signer]
        payload = user_signed_payload(primary, field_list, working)
        recovered = Account.recover_message(
            encode_typed_data(full_message=payload),
            vrs=[signed["v"], signed["r"], signed["s"]],
        )
        assert recovered.lower() == expected
        assert signed["v"] in (27, 28)


def test_probe_signing_sources_have_no_0x_64_hex_literal() -> None:
    for path in (_PROBE_SIGNING, _PROBE_TEST):
        assert _OX64.search(path.read_text(encoding="utf-8")) is None
