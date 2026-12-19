"""Build Hyperliquid signing vectors with the official SDK.

Dev tool only. Run it with the oracle virtual environment, not the project
environment. It imports the SDK and the standard library. It does not import
pluri_api and it does not call the network.

Throwaway keys are sha256 of a seed label. They are not real keys and they
are not written to the output file.
"""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from importlib.metadata import version
from pathlib import Path

from hyperliquid.utils.signing import (
    Account,
    action_hash,
    float_to_wire,
    order_request_to_order_wire,
    order_wires_to_order_action,
    sign_l1_action,
)
from hyperliquid.utils.types import Cloid

_OUT = (
    Path(__file__).resolve().parents[1]
    / "tests"
    / "fixtures"
    / "hyperliquid"
    / "signing_vectors.json"
)
_SEEDS = (
    "throwaway-signing-seed-1",
    "throwaway-signing-seed-2",
    "throwaway-signing-seed-3",
)
_PRICES = ("1", "1.500", "0.00000001", "100000", "12.3400", "0.1", "99999999.12345678")
_SIZES = ("1", "0.0100", "0.00000001", "100000", "2.500", "0.1")
_TIFS = ("Gtc", "Ioc", "Alo")


def main() -> None:
    cases = _cases()
    if len(cases) < 120:
        raise SystemExit("fewer than 120 signing cases")
    payload = {
        "header": {
            "sdk": "hyperliquid-python-sdk",
            "sdk_version": version("hyperliquid-python-sdk"),
            "eth_account_version": version("eth-account"),
            "note": (
                "Throwaway keys are sha256 of the seed label. "
                "Hashes, signature parts, and addresses have no 0x prefix."
            ),
        },
        "cases": cases,
    }
    _OUT.parent.mkdir(parents=True, exist_ok=True)
    _OUT.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {len(cases)} cases to {_OUT}")


def _cases() -> list[dict[str, object]]:
    cases: list[dict[str, object]] = []
    index = 0
    for network in ("mainnet", "testnet"):
        for vault in (False, True):
            for expires in (False, True):
                for is_buy in (False, True):
                    for reduce_only in (False, True):
                        for tif in _TIFS:
                            for with_client in (False, True):
                                cases.append(
                                    _order_case(
                                        index,
                                        network,
                                        vault,
                                        expires,
                                        [
                                            {
                                                "asset_index": index % 5,
                                                "is_buy": is_buy,
                                                "price": _PRICES[index % len(_PRICES)],
                                                "size": _SIZES[index % len(_SIZES)],
                                                "reduce_only": reduce_only,
                                                "tif": tif,
                                                "client_id": (
                                                    _client_id(index) if with_client else None
                                                ),
                                            }
                                        ],
                                    )
                                )
                                index += 1
                cases.append(
                    _order_case(
                        index,
                        network,
                        vault,
                        expires,
                        [
                            {
                                "asset_index": 0,
                                "is_buy": True,
                                "price": "1.500",
                                "size": "0.0100",
                                "reduce_only": False,
                                "tif": "Gtc",
                                "client_id": None,
                            },
                            {
                                "asset_index": 1,
                                "is_buy": False,
                                "price": "100000",
                                "size": "2.500",
                                "reduce_only": True,
                                "tif": "Alo",
                                "client_id": _client_id(index),
                            },
                        ],
                    )
                )
                index += 1
                cases.append(
                    _cancel_case(
                        index,
                        network,
                        vault,
                        expires,
                        [{"asset_index": 0, "oid": 1}, {"asset_index": 4, "oid": 99}],
                    )
                )
                index += 1
                cases.append(
                    _cancel_by_cloid_case(
                        index,
                        network,
                        vault,
                        expires,
                        [
                            {"asset_index": 0, "client_id": _client_id(index)},
                            {"asset_index": 2, "client_id": _client_id(index + 17)},
                        ],
                    )
                )
                index += 1
    cases.append(
        _update_leverage_case(
            index,
            "testnet",
            False,
            True,
            3,
            True,
            20,
        )
    )
    index += 1
    cases.append(
        _cancel_by_oid_case(
            index,
            "testnet",
            False,
            True,
            [{"asset_index": 3, "oid": 77738308}, {"asset_index": 4, "oid": 99}],
        )
    )
    return cases


def _order_case(
    index: int,
    network: str,
    vault: bool,
    expires: bool,
    orders: list[dict[str, object]],
) -> dict[str, object]:
    wires = []
    for order in orders:
        price = _sdk_number(str(order["price"]))
        size = _sdk_number(str(order["size"]))
        request: dict[str, object] = {
            "coin": "BTC",
            "is_buy": order["is_buy"],
            "sz": size,
            "limit_px": price,
            "order_type": {"limit": {"tif": order["tif"]}},
            "reduce_only": order["reduce_only"],
        }
        client_id = order["client_id"]
        if isinstance(client_id, str):
            request["cloid"] = Cloid(client_id)
        wires.append(order_request_to_order_wire(request, int(order["asset_index"])))
    action = order_wires_to_order_action(wires)
    return _signed_case(
        index,
        network,
        vault,
        expires,
        {"kind": "order", "grouping": "na", "orders": orders},
        action,
    )


def _cancel_by_oid_case(
    index: int,
    network: str,
    vault: bool,
    expires: bool,
    cancels: list[dict[str, int]],
) -> dict[str, object]:
    # Official SDK bulk_cancel wire form: type, cancels, then a and o.
    action = {
        "type": "cancel",
        "cancels": [{"a": item["asset_index"], "o": item["oid"]} for item in cancels],
    }
    return _signed_case(
        index,
        network,
        vault,
        expires,
        {"kind": "cancel_by_oid", "cancels": cancels},
        action,
    )


def _cancel_case(
    index: int,
    network: str,
    vault: bool,
    expires: bool,
    cancels: list[dict[str, int]],
) -> dict[str, object]:
    action = {
        "type": "cancel",
        "cancels": [{"a": item["asset_index"], "o": item["oid"]} for item in cancels],
    }
    return _signed_case(
        index,
        network,
        vault,
        expires,
        {"kind": "cancel", "cancels": cancels},
        action,
    )


def _cancel_by_cloid_case(
    index: int,
    network: str,
    vault: bool,
    expires: bool,
    cancels: list[dict[str, object]],
) -> dict[str, object]:
    action = {
        "type": "cancelByCloid",
        "cancels": [
            {"asset": item["asset_index"], "cloid": Cloid(str(item["client_id"])).to_raw()}
            for item in cancels
        ],
    }
    return _signed_case(
        index,
        network,
        vault,
        expires,
        {"kind": "cancel_by_cloid", "cancels": cancels},
        action,
    )


def _update_leverage_case(
    index: int,
    network: str,
    vault: bool,
    expires: bool,
    asset_index: int,
    is_cross: bool,
    leverage: int,
) -> dict[str, object]:
    action = {
        "type": "updateLeverage",
        "asset": asset_index,
        "isCross": is_cross,
        "leverage": leverage,
    }
    return _signed_case(
        index,
        network,
        vault,
        expires,
        {
            "kind": "update_leverage",
            "asset_index": asset_index,
            "is_cross": is_cross,
            "leverage": leverage,
        },
        action,
    )


def _signed_case(
    index: int,
    network: str,
    vault: bool,
    expires: bool,
    inputs: dict[str, object],
    action: dict[str, object],
) -> dict[str, object]:
    seed = _SEEDS[index % len(_SEEDS)]
    nonce = 1_700_000_000_000 + index
    vault_address = _vault_address() if vault else None
    expires_after = 1_700_000_100_000 + index if expires else None
    wallet = Account.from_key(_key(seed))
    digest = action_hash(action, vault_address, nonce, expires_after)
    signature = sign_l1_action(
        wallet,
        action,
        vault_address,
        nonce,
        expires_after,
        network == "mainnet",
    )
    return {
        "seed_label": seed,
        "network": network,
        "nonce": nonce,
        "vault_address": None if vault_address is None else _strip_0x(vault_address),
        "expires_after": expires_after,
        "inputs": inputs,
        "action": action,
        "action_hash": digest.hex(),
        "r": _sig_part(signature["r"]),
        "s": _sig_part(signature["s"]),
        "v": signature["v"],
    }


def _sdk_number(text: str) -> float:
    expected = _plain_decimal(text)
    encoded = float_to_wire(float(text))
    if encoded != expected:
        raise SystemExit("SDK wire text does not match the decimal string")
    return float(text)


def _plain_decimal(text: str) -> str:
    plain = format(Decimal(text), "f")
    if "." in plain:
        plain = plain.rstrip("0").rstrip(".")
    if plain in {"", "-0"}:
        return "0"
    return plain


def _key(seed: str) -> bytes:
    return hashlib.sha256(seed.encode()).digest()


def _vault_address() -> str:
    digest = hashlib.sha256(b"throwaway-vault-address").hexdigest()
    return "0x" + digest[:40]


def _client_id(index: int) -> str:
    digest = hashlib.sha256(f"throwaway-client-id-{index}".encode()).hexdigest()
    return "0x" + digest[:32]


def _strip_0x(value: str) -> str:
    if value[:2].lower() == "0x":
        return value[2:]
    return value


def _sig_part(value: str) -> str:
    text = _strip_0x(value).lower()
    if len(text) > 64 or text == "" or any(char not in "0123456789abcdef" for char in text):
        raise SystemExit("signature part is invalid")
    # Store the SDK to_hex form: minimal hex, leading zeros omitted.
    return text.lstrip("0") or "0"


if __name__ == "__main__":
    main()
