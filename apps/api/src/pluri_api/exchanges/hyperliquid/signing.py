"""Offline Hyperliquid L1 action signing. Pure functions: no I/O and no logging.

The private key is accepted only as an argument. It is never stored, logged,
or included in an error message.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal

import msgpack
from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_utils import keccak
from pydantic import SecretStr

from pluri_api.domain.errors import ValidationFailed
from pluri_api.exchanges.hyperliquid.info_client import HyperliquidNetwork
from pluri_api.exchanges.hyperliquid.instruments import format_wire_decimal

_TIFS = frozenset({"Gtc", "Ioc", "Alo"})
_GROUPINGS = frozenset({"na", "normalTpsl", "positionTpsl"})
_HEX = frozenset("0123456789abcdef")
_DOMAIN = {
    "chainId": 1337,
    "name": "Exchange",
    "verifyingContract": "0x0000000000000000000000000000000000000000",
    "version": "1",
}
_TYPED_DATA_TYPES = {
    "Agent": [
        {"name": "source", "type": "string"},
        {"name": "connectionId", "type": "bytes32"},
    ],
    "EIP712Domain": [
        {"name": "name", "type": "string"},
        {"name": "version", "type": "string"},
        {"name": "chainId", "type": "uint256"},
        {"name": "verifyingContract", "type": "address"},
    ],
}


def action_hash(
    action: object,
    nonce: int,
    vault_address: str | None = None,
    expires_after: int | None = None,
) -> bytes:
    """Keccak-256 of the packed action, nonce, vault marker, and optional expiry.

    The action's key order is preserved. Addresses are lowercased before use.
    """
    _check_action(action)
    try:
        packed = msgpack.packb(action)
    except (TypeError, OverflowError, ValueError, msgpack.exceptions.PackException):
        raise ValidationFailed("action could not be packed") from None
    if not isinstance(packed, bytes):
        raise ValidationFailed("action could not be packed")
    data = packed + _uint64(nonce, "nonce is invalid").to_bytes(8, "big")
    if vault_address is None:
        data += b"\x00"
    else:
        data += b"\x01" + _address_bytes(vault_address)
    if expires_after is not None:
        data += b"\x00" + _uint64(expires_after, "expires_after is invalid").to_bytes(8, "big")
    digest = keccak(data)
    if len(digest) != 32:
        raise ValidationFailed("action hash is invalid")
    return digest


def l1_typed_data(connection_id: bytes, network: HyperliquidNetwork) -> dict[str, object]:
    """EIP-712 payload for the phantom agent. connection_id is the action hash."""
    if not isinstance(connection_id, bytes) or len(connection_id) != 32:
        raise ValidationFailed("connection id is invalid")
    source = _phantom_source(network)
    return {
        "domain": dict(_DOMAIN),
        "types": {
            "Agent": [dict(item) for item in _TYPED_DATA_TYPES["Agent"]],
            "EIP712Domain": [dict(item) for item in _TYPED_DATA_TYPES["EIP712Domain"]],
        },
        "primaryType": "Agent",
        "message": {"source": source, "connectionId": connection_id},
    }


def sign_l1_action(
    private_key: SecretStr | bytes,
    action: object,
    nonce: int,
    network: HyperliquidNetwork,
    vault_address: str | None = None,
    expires_after: int | None = None,
) -> dict[str, str | int]:
    """Sign one L1 action. Returns r and s as 0x plus minimal hex, and v."""
    key = _key_bytes(private_key)
    digest = action_hash(action, nonce, vault_address, expires_after)
    payload = l1_typed_data(digest, network)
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


def order_wire(
    asset_index: int,
    is_buy: bool,
    price: Decimal,
    size: Decimal,
    reduce_only: bool,
    tif: str,
    client_id: str | None = None,
) -> dict[str, object]:
    """One limit order in the SDK wire key order."""
    wire: dict[str, object] = {
        "a": _asset_index(asset_index),
        "b": _flag(is_buy, "is_buy is invalid"),
        "p": format_wire_decimal(_positive_decimal(price, "price must be greater than zero")),
        "s": format_wire_decimal(_positive_decimal(size, "size must be greater than zero")),
        "r": _flag(reduce_only, "reduce_only is invalid"),
        "t": {"limit": {"tif": _tif(tif)}},
    }
    if client_id is not None:
        wire["c"] = _client_id(client_id)
    return wire


def order_action(orders: Sequence[Mapping[str, object]], grouping: str = "na") -> dict[str, object]:
    """An order action. grouping defaults to na. No builder fee is attached."""
    if grouping not in _GROUPINGS:
        raise ValidationFailed("grouping is invalid")
    if not isinstance(orders, Sequence) or isinstance(orders, (str, bytes)):
        raise ValidationFailed("orders are invalid")
    wires: list[dict[str, object]] = []
    for order in orders:
        if not isinstance(order, Mapping):
            raise ValidationFailed("orders are invalid")
        wire = dict(order)
        if "c" in wire:
            wire["c"] = _client_id(wire["c"])
        wires.append(wire)
    if len(wires) == 0:
        raise ValidationFailed("orders must not be empty")
    return {"type": "order", "orders": wires, "grouping": grouping}


def cancel_action(cancels: Sequence[Mapping[str, object]]) -> dict[str, object]:
    """A cancel-by-order-id action. Each item has asset_index and oid."""
    items: list[dict[str, int]] = []
    for cancel in _cancel_items(cancels):
        items.append({"a": _asset_index(cancel.get("asset_index")), "o": _oid(cancel.get("oid"))})
    if len(items) == 0:
        raise ValidationFailed("cancels must not be empty")
    return {"type": "cancel", "cancels": items}


def cancel_by_oid_action(cancels: Sequence[Mapping[str, object]]) -> dict[str, object]:
    """Cancel by exchange order id. Official key order is type, cancels, then a, o."""
    return cancel_action(cancels)


def update_leverage_action(asset_index: int, is_cross: bool, leverage: int) -> dict[str, object]:
    """An updateLeverage action. Key order is type, asset, isCross, leverage."""
    if isinstance(leverage, bool) or not isinstance(leverage, int) or leverage < 1:
        raise ValidationFailed("leverage is invalid")
    return {
        "type": "updateLeverage",
        "asset": _asset_index(asset_index),
        "isCross": _flag(is_cross, "is_cross is invalid"),
        "leverage": leverage,
    }


def cancel_by_cloid_action(cancels: Sequence[Mapping[str, object]]) -> dict[str, object]:
    """A cancel-by-client-id action. Each item has asset_index and client_id."""
    items: list[dict[str, object]] = []
    for cancel in _cancel_items(cancels):
        items.append(
            {
                "asset": _asset_index(cancel.get("asset_index")),
                "cloid": _client_id(cancel.get("client_id")),
            }
        )
    if len(items) == 0:
        raise ValidationFailed("cancels must not be empty")
    return {"type": "cancelByCloid", "cancels": items}


def _phantom_source(network: HyperliquidNetwork) -> str:
    if network is HyperliquidNetwork.MAINNET:
        return "a"
    if network is HyperliquidNetwork.TESTNET:
        return "b"
    raise ValidationFailed("network is invalid")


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
    # Same form as the SDK: eth_utils.to_hex uses hex(value), with no zero padding.
    return hex(value)


def _uint64(value: object, message: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0 or value >= 2**64:
        raise ValidationFailed(message)
    return value


def _address_bytes(address: object) -> bytes:
    if not isinstance(address, str) or address == "":
        raise ValidationFailed("vault address is invalid")
    text = address.lower()
    if text.startswith("0x"):
        text = text[2:]
    if len(text) != 40 or any(char not in _HEX for char in text):
        raise ValidationFailed("vault address is invalid")
    return bytes.fromhex(text)


def _asset_index(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValidationFailed("asset index is invalid")
    return value


def _oid(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValidationFailed("order id is invalid")
    return value


def _flag(value: object, message: str) -> bool:
    if not isinstance(value, bool):
        raise ValidationFailed(message)
    return value


def _tif(value: object) -> str:
    if not isinstance(value, str) or value not in _TIFS:
        raise ValidationFailed("tif is invalid")
    return value


def _positive_decimal(value: object, message: str) -> object:
    if isinstance(value, Decimal) and value.is_finite() and value <= 0:
        raise ValidationFailed(message)
    return value


def _check_action(value: object) -> None:
    # bool is a subclass of int, so it must be accepted before the int check.
    if isinstance(value, bool) or isinstance(value, str):
        return
    if isinstance(value, int):
        if value < 0 or value >= 2**64:
            raise ValidationFailed("action is invalid")
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValidationFailed("action is invalid")
            _check_action(item)
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            _check_action(item)
        return
    raise ValidationFailed("action is invalid")


def _client_id(value: object) -> str:
    if not isinstance(value, str):
        raise ValidationFailed("client id is invalid")
    # The prefix must already be lowercase "0x". "0X" is rejected.
    if not value.startswith("0x") or len(value) != 34:
        raise ValidationFailed("client id is invalid")
    text = value[2:]
    if any(char not in "0123456789abcdefABCDEF" for char in text):
        raise ValidationFailed("client id is invalid")
    # The exchange rebuilds the signed bytes from its own parsed copy.
    # Lowercasing here makes the bytes we sign match that copy.
    return "0x" + text.lower()


def _cancel_items(cancels: object) -> list[Mapping[str, object]]:
    if not isinstance(cancels, Sequence) or isinstance(cancels, (str, bytes)):
        raise ValidationFailed("cancels are invalid")
    items: list[Mapping[str, object]] = []
    for cancel in cancels:
        if not isinstance(cancel, Mapping):
            raise ValidationFailed("cancels are invalid")
        items.append(cancel)
    return items
