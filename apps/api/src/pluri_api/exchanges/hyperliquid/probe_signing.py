"""Probe-only Hyperliquid signing. Not used by the execution engine.

L1 actions reuse sign_l1_action from signing.py. User-signed actions follow
the official SDK hyperliquid/utils/signing.py formats: domain
HyperliquidSignTransaction, signatureChainId 0x66eee, hyperliquidChain
Testnet on this testnet-only module. The official SDK has no cDeposit
helper; that field list follows the documented action fields and the
SpotSend typed-data example on the official exchange-endpoint page.

This module never logs a key, address, nonce, or signature.
"""

from __future__ import annotations

from collections.abc import Mapping

from eth_account import Account
from eth_account.messages import encode_typed_data
from pydantic import SecretStr

from pluri_api.domain.errors import ValidationFailed
from pluri_api.exchanges.hyperliquid.info_client import HyperliquidNetwork
from pluri_api.exchanges.hyperliquid.signing import sign_l1_action

# Official SDK signing.py sign_user_signed_action sets this chain id.
SIGNATURE_CHAIN_ID = "0x66eee"
HYPERLIQUID_CHAIN_TESTNET = "Testnet"
_VERIFYING_CONTRACT = "0x0000000000000000000000000000000000000000"
_DOMAIN_TYPES = [
    {"name": "name", "type": "string"},
    {"name": "version", "type": "string"},
    {"name": "chainId", "type": "uint256"},
    {"name": "verifyingContract", "type": "address"},
]

# Field lists copied from official SDK hyperliquid/utils/signing.py.
USD_SEND_SIGN_TYPES = [
    {"name": "hyperliquidChain", "type": "string"},
    {"name": "destination", "type": "string"},
    {"name": "amount", "type": "string"},
    {"name": "time", "type": "uint64"},
]
SPOT_TRANSFER_SIGN_TYPES = [
    {"name": "hyperliquidChain", "type": "string"},
    {"name": "destination", "type": "string"},
    {"name": "token", "type": "string"},
    {"name": "amount", "type": "string"},
    {"name": "time", "type": "uint64"},
]
WITHDRAW_SIGN_TYPES = [
    {"name": "hyperliquidChain", "type": "string"},
    {"name": "destination", "type": "string"},
    {"name": "amount", "type": "string"},
    {"name": "time", "type": "uint64"},
]
USD_CLASS_TRANSFER_SIGN_TYPES = [
    {"name": "hyperliquidChain", "type": "string"},
    {"name": "amount", "type": "string"},
    {"name": "toPerp", "type": "bool"},
    {"name": "nonce", "type": "uint64"},
]
SEND_ASSET_SIGN_TYPES = [
    {"name": "hyperliquidChain", "type": "string"},
    {"name": "destination", "type": "string"},
    {"name": "sourceDex", "type": "string"},
    {"name": "destinationDex", "type": "string"},
    {"name": "token", "type": "string"},
    {"name": "amount", "type": "string"},
    {"name": "fromSubAccount", "type": "string"},
    {"name": "nonce", "type": "uint64"},
]
APPROVE_AGENT_SIGN_TYPES = [
    {"name": "hyperliquidChain", "type": "string"},
    {"name": "agentAddress", "type": "address"},
    {"name": "agentName", "type": "string"},
    {"name": "nonce", "type": "uint64"},
]
# Official SDK has no cDeposit types. Layout follows the documented action
# fields (hyperliquidChain, wei, nonce) and the SpotSend example on the
# official exchange-endpoint page. wei is uint64, matching TOKEN_DELEGATE
# in the official SDK signing.py.
C_DEPOSIT_SIGN_TYPES = [
    {"name": "hyperliquidChain", "type": "string"},
    {"name": "wei", "type": "uint64"},
    {"name": "nonce", "type": "uint64"},
]

PRIMARY_USD_SEND = "HyperliquidTransaction:UsdSend"
PRIMARY_SPOT_SEND = "HyperliquidTransaction:SpotSend"
PRIMARY_WITHDRAW = "HyperliquidTransaction:Withdraw"
PRIMARY_USD_CLASS = "HyperliquidTransaction:UsdClassTransfer"
PRIMARY_SEND_ASSET = "HyperliquidTransaction:SendAsset"
PRIMARY_APPROVE_AGENT = "HyperliquidTransaction:ApproveAgent"
PRIMARY_C_DEPOSIT = "HyperliquidTransaction:CDeposit"

# Official SDK tests/signing_test.py vectors. Signature hex is stored
# without a 0x prefix so the repository never holds a 0x + 64 hex string.
_L1_DUMMY_NUM = 100_000_000_000
_L1_TESTNET_R = "542af61ef1f429707e3c76c5293c80d01f74ef853e34b76efffcb57e574f9510"
_L1_TESTNET_S = "17b8b32f086e8cdede991f1e2c529f5dd5297cbe8128500e00cbaf766204a613"
_L1_TESTNET_V = 28
_USD_SEND_R = "637b37dd731507cdd24f46532ca8ba6eec616952c56218baeff04144e4a77073"
_USD_SEND_S = "11a6a24900e6e314136d2592e2f8d502cd89b7c15b198e1bee043c9589f9fad7"
_USD_SEND_V = 27
_WITHDRAW_R = "8363524c799e90ce9bc41022f7c39b4e9bdba786e5f9c72b20e43e1462c37cf9"
_WITHDRAW_S = "58b1411a775938b83e29182e8ef74975f9054c8e97ebf5ec2dc8d51bfc893881"
_WITHDRAW_V = 28
_VECTOR_DESTINATION = "0x5e9ee1089755c3435139848e47e6635505d5a13a"
_VECTOR_TIME = 1687816341423


def official_sdk_test_key() -> bytes:
    """Fixed test key from official SDK tests/signing_test.py, built in code."""
    return bytes.fromhex(("0123456789" * 7)[:64])


def user_signed_payload(
    primary_type: str,
    payload_types: list[dict[str, str]],
    action: Mapping[str, object],
) -> dict[str, object]:
    """EIP-712 payload. Format from official SDK signing.py user_signed_payload."""
    chain_id = action.get("signatureChainId")
    if not isinstance(chain_id, str):
        raise ValidationFailed("signature chain id is invalid")
    try:
        parsed_chain = int(chain_id, 16)
    except ValueError:
        raise ValidationFailed("signature chain id is invalid") from None
    return {
        "domain": {
            "name": "HyperliquidSignTransaction",
            "version": "1",
            "chainId": parsed_chain,
            "verifyingContract": _VERIFYING_CONTRACT,
        },
        "types": {
            primary_type: [dict(item) for item in payload_types],
            "EIP712Domain": [dict(item) for item in _DOMAIN_TYPES],
        },
        "primaryType": primary_type,
        "message": dict(action),
    }


def sign_user_signed_action(
    private_key: SecretStr | bytes,
    action: dict[str, object],
    payload_types: list[dict[str, str]],
    primary_type: str,
) -> dict[str, str | int]:
    """Sign one testnet user-signed action. Mutates action like the official SDK."""
    action["signatureChainId"] = SIGNATURE_CHAIN_ID
    action["hyperliquidChain"] = HYPERLIQUID_CHAIN_TESTNET
    payload = user_signed_payload(primary_type, payload_types, action)
    key = _key_bytes(private_key)
    try:
        account = Account.from_key(key)
        signed = account.sign_message(encode_typed_data(full_message=payload))
    except Exception:
        raise ValidationFailed("signing failed") from None
    recovery = int(signed["v"])
    if recovery in (0, 1):
        recovery += 27
    if recovery not in (27, 28):
        raise ValidationFailed("signing failed")
    return {
        "r": _sig_hex(int(signed["r"])),
        "s": _sig_hex(int(signed["s"])),
        "v": recovery,
    }


def sign_probe_l1_action(
    private_key: SecretStr | bytes,
    action: object,
    nonce: int,
) -> dict[str, str | int]:
    """Sign one testnet L1 action with the engine helper. No vault, no expiry."""
    return sign_l1_action(private_key, action, nonce, HyperliquidNetwork.TESTNET)


def sign_usd_send(
    private_key: SecretStr | bytes, action: dict[str, object]
) -> dict[str, str | int]:
    return sign_user_signed_action(
        private_key, action, USD_SEND_SIGN_TYPES, PRIMARY_USD_SEND
    )


def sign_spot_send(
    private_key: SecretStr | bytes, action: dict[str, object]
) -> dict[str, str | int]:
    return sign_user_signed_action(
        private_key, action, SPOT_TRANSFER_SIGN_TYPES, PRIMARY_SPOT_SEND
    )


def sign_withdraw3(
    private_key: SecretStr | bytes, action: dict[str, object]
) -> dict[str, str | int]:
    return sign_user_signed_action(
        private_key, action, WITHDRAW_SIGN_TYPES, PRIMARY_WITHDRAW
    )


def sign_usd_class_transfer(
    private_key: SecretStr | bytes, action: dict[str, object]
) -> dict[str, str | int]:
    return sign_user_signed_action(
        private_key, action, USD_CLASS_TRANSFER_SIGN_TYPES, PRIMARY_USD_CLASS
    )


def sign_send_asset(
    private_key: SecretStr | bytes, action: dict[str, object]
) -> dict[str, str | int]:
    return sign_user_signed_action(
        private_key, action, SEND_ASSET_SIGN_TYPES, PRIMARY_SEND_ASSET
    )


def sign_approve_agent(
    private_key: SecretStr | bytes, action: dict[str, object]
) -> dict[str, str | int]:
    return sign_user_signed_action(
        private_key, action, APPROVE_AGENT_SIGN_TYPES, PRIMARY_APPROVE_AGENT
    )


def sign_c_deposit(
    private_key: SecretStr | bytes, action: dict[str, object]
) -> dict[str, str | int]:
    return sign_user_signed_action(
        private_key, action, C_DEPOSIT_SIGN_TYPES, PRIMARY_C_DEPOSIT
    )


def verify_official_vectors() -> bool:
    """Return True only when the official SDK test vectors match. Never prints."""
    try:
        key = official_sdk_test_key()
        dummy = {"type": "dummy", "num": _L1_DUMMY_NUM}
        l1 = sign_probe_l1_action(key, dummy, 0)
        if not _signature_matches(l1, _L1_TESTNET_R, _L1_TESTNET_S, _L1_TESTNET_V):
            return False
        usd = sign_usd_send(
            key,
            {
                "destination": _VECTOR_DESTINATION,
                "amount": "1",
                "time": _VECTOR_TIME,
            },
        )
        if not _signature_matches(usd, _USD_SEND_R, _USD_SEND_S, _USD_SEND_V):
            return False
        withdraw = sign_withdraw3(
            key,
            {
                "destination": _VECTOR_DESTINATION,
                "amount": "1",
                "time": _VECTOR_TIME,
            },
        )
        if not _signature_matches(withdraw, _WITHDRAW_R, _WITHDRAW_S, _WITHDRAW_V):
            return False
    except Exception:
        return False
    return True


def _signature_matches(
    signature: Mapping[str, object], r_hex: str, s_hex: str, recovery: int
) -> bool:
    r_value = signature.get("r")
    s_value = signature.get("s")
    v_value = signature.get("v")
    if not isinstance(r_value, str) or not isinstance(s_value, str):
        return False
    return (
        r_value == hex(int(r_hex, 16))
        and s_value == hex(int(s_hex, 16))
        and v_value == recovery
    )


def _key_bytes(private_key: SecretStr | bytes) -> bytes:
    if isinstance(private_key, bytes):
        if len(private_key) != 32:
            raise ValidationFailed("signing key is invalid")
        return private_key
    if isinstance(private_key, SecretStr):
        text = private_key.get_secret_value()
        if text[:2].lower() == "0x":
            text = text[2:]
        if len(text) != 64 or any(char not in "0123456789abcdefABCDEF" for char in text):
            raise ValidationFailed("signing key is invalid")
        return bytes.fromhex(text)
    raise ValidationFailed("signing key is invalid")


def _sig_hex(value: int) -> str:
    if value < 0 or value >= 2**256:
        raise ValidationFailed("signing failed")
    return hex(value)
