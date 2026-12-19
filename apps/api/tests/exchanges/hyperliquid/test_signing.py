"""Offline Hyperliquid signing. No SDK import and no network."""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from pathlib import Path

import pytest
from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_utils import keccak
from pydantic import SecretStr

from pluri_api.domain.errors import ValidationFailed
from pluri_api.exchanges.hyperliquid.info_client import HyperliquidNetwork
from pluri_api.exchanges.hyperliquid.signing import (
    action_hash,
    cancel_action,
    cancel_by_cloid_action,
    cancel_by_oid_action,
    l1_typed_data,
    order_action,
    order_wire,
    sign_l1_action,
    update_leverage_action,
)

_VECTORS = Path(__file__).resolve().parents[2] / "fixtures" / "hyperliquid" / "signing_vectors.json"
_NETWORKS = {
    "mainnet": HyperliquidNetwork.MAINNET,
    "testnet": HyperliquidNetwork.TESTNET,
}
# Hand-written msgpack for {"type":"cancel","cancels":[{"a":0,"o":1}]}.
# fixmap, fixstr keys, nested array and map, and the two small integers.
_CANCEL_MSGPACK = bytes.fromhex("82a474797065a663616e63656ca763616e63656c739182a16100a16f01")


def _vectors() -> dict[str, object]:
    return json.loads(_VECTORS.read_text(encoding="utf-8"))


def _key(seed_label: str) -> bytes:
    return hashlib.sha256(seed_label.encode()).digest()


def _cases() -> list[dict[str, object]]:
    payload = _vectors()
    cases = payload["cases"]
    assert isinstance(cases, list)
    return cases


def _build_action(inputs: dict[str, object]) -> dict[str, object]:
    kind = inputs["kind"]
    if kind == "order":
        orders = inputs["orders"]
        assert isinstance(orders, list)
        wires = []
        for order in orders:
            assert isinstance(order, dict)
            client_id = order["client_id"]
            wires.append(
                order_wire(
                    order["asset_index"],
                    order["is_buy"],
                    Decimal(order["price"]),
                    Decimal(order["size"]),
                    order["reduce_only"],
                    order["tif"],
                    None if client_id is None else client_id,
                )
            )
        grouping = inputs["grouping"]
        assert isinstance(grouping, str)
        return order_action(wires, grouping)
    if kind == "cancel":
        cancels = inputs["cancels"]
        assert isinstance(cancels, list)
        return cancel_action(cancels)
    if kind == "cancel_by_oid":
        cancels = inputs["cancels"]
        assert isinstance(cancels, list)
        return cancel_by_oid_action(cancels)
    if kind == "cancel_by_cloid":
        cancels = inputs["cancels"]
        assert isinstance(cancels, list)
        return cancel_by_cloid_action(cancels)
    if kind == "update_leverage":
        return update_leverage_action(
            inputs["asset_index"],
            inputs["is_cross"],
            inputs["leverage"],
        )
    raise AssertionError("unknown vector kind")


def _same_action(left: object, right: object) -> None:
    if isinstance(left, dict) and isinstance(right, dict):
        assert list(left) == list(right)
        for key in left:
            _same_action(left[key], right[key])
        return
    if isinstance(left, list) and isinstance(right, list):
        assert len(left) == len(right)
        for first, second in zip(left, right, strict=True):
            _same_action(first, second)
        return
    assert left == right
    assert type(left) is type(right)


def test_cancel_action_msgpack_bytes_are_the_hand_written_bytes() -> None:
    action = {"type": "cancel", "cancels": [{"a": 0, "o": 1}]}
    nonce = 1
    preimage = _CANCEL_MSGPACK + nonce.to_bytes(8, "big") + b"\x00"
    assert action_hash(action, nonce) == keccak(preimage)


def test_cancel_by_oid_vector_matches_builder_hash_and_signature() -> None:
    matches = [case for case in _cases() if case["inputs"]["kind"] == "cancel_by_oid"]
    assert len(matches) == 1
    case = matches[0]
    inputs = case["inputs"]
    assert isinstance(inputs, dict)
    cancels = inputs["cancels"]
    assert isinstance(cancels, list)
    built = cancel_by_oid_action(cancels)
    assert list(built) == ["type", "cancels"]
    items = built["cancels"]
    assert isinstance(items, list)
    for item in items:
        assert isinstance(item, dict)
        assert list(item) == ["a", "o"]
    _same_action(built, case["action"])
    digest = action_hash(built, case["nonce"], None, case["expires_after"])
    assert digest.hex() == case["action_hash"]
    signed = sign_l1_action(
        _key(str(case["seed_label"])),
        built,
        case["nonce"],
        HyperliquidNetwork.TESTNET,
        None,
        case["expires_after"],
    )
    assert signed["r"] == "0x" + str(case["r"])
    assert signed["s"] == "0x" + str(case["s"])
    assert signed["v"] == case["v"]


def test_update_leverage_vector_matches_builder_hash_and_signature() -> None:
    matches = [case for case in _cases() if case["inputs"]["kind"] == "update_leverage"]
    assert len(matches) == 1
    case = matches[0]
    inputs = case["inputs"]
    assert isinstance(inputs, dict)
    asset_index = inputs["asset_index"]
    is_cross = inputs["is_cross"]
    leverage = inputs["leverage"]
    assert isinstance(asset_index, int)
    assert isinstance(is_cross, bool)
    assert isinstance(leverage, int)
    built = update_leverage_action(asset_index, is_cross, leverage)
    assert list(built) == ["type", "asset", "isCross", "leverage"]
    _same_action(built, case["action"])
    digest = action_hash(built, case["nonce"], None, case["expires_after"])
    assert digest.hex() == case["action_hash"]
    signed = sign_l1_action(
        _key(str(case["seed_label"])),
        built,
        case["nonce"],
        HyperliquidNetwork.TESTNET,
        None,
        case["expires_after"],
    )
    assert signed["r"] == "0x" + str(case["r"])
    assert signed["s"] == "0x" + str(case["s"])
    assert signed["v"] == case["v"]


def test_vectors_match_builders_hashes_and_signatures() -> None:
    cases = _cases()
    assert len(cases) >= 120
    header = _vectors()["header"]
    assert isinstance(header, dict)
    assert header["sdk_version"] == "0.24.1"
    assert isinstance(header["eth_account_version"], str)
    for case in cases:
        inputs = case["inputs"]
        recorded = case["action"]
        assert isinstance(inputs, dict)
        assert isinstance(recorded, dict)
        built = _build_action(inputs)
        _same_action(built, recorded)
        vault = case["vault_address"]
        vault_address = None if vault is None else "0x" + str(vault)
        expires = case["expires_after"]
        digest = action_hash(built, case["nonce"], vault_address, expires)
        assert digest.hex() == case["action_hash"]
        network = _NETWORKS[str(case["network"])]
        signed = sign_l1_action(
            _key(str(case["seed_label"])),
            built,
            case["nonce"],
            network,
            vault_address,
            expires,
        )
        assert signed["r"] == "0x" + str(case["r"])
        assert signed["s"] == "0x" + str(case["s"])
        assert signed["v"] == case["v"]
        assert not str(case["r"]).startswith("0")
        assert not str(case["s"]).startswith("0")
        assert len(str(case["action_hash"])) == 64


def test_every_vector_signature_recovers_the_signing_address() -> None:
    for case in _cases():
        inputs = case["inputs"]
        assert isinstance(inputs, dict)
        action = _build_action(inputs)
        vault = case["vault_address"]
        vault_address = None if vault is None else "0x" + str(vault)
        network = _NETWORKS[str(case["network"])]
        digest = action_hash(action, case["nonce"], vault_address, case["expires_after"])
        typed = l1_typed_data(digest, network)
        key = _key(str(case["seed_label"]))
        recovered = Account.recover_message(
            encode_typed_data(full_message=typed),
            vrs=(case["v"], int(str(case["r"]), 16), int(str(case["s"]), 16)),
        )
        expected = Account.from_key(key).address
        assert recovered.lower() == expected.lower()


def test_signing_key_never_appears_in_repr_or_errors() -> None:
    raw = hashlib.sha256(b"throwaway-negative-key").digest()
    secret = SecretStr(raw.hex())
    action = cancel_action([{"asset_index": 0, "oid": 1}])
    signed = sign_l1_action(secret, action, 1, HyperliquidNetwork.TESTNET)
    rendered = repr(signed) + str(signed) + repr(secret)
    assert raw.hex() not in rendered
    assert raw.hex() not in repr(secret)
    with pytest.raises(ValidationFailed) as caught:
        sign_l1_action(raw[:31], action, 1, HyperliquidNetwork.TESTNET)
    text = str(caught.value) + repr(caught.value)
    assert raw.hex() not in text
    assert raw[:31].hex() not in text
    with pytest.raises(ValidationFailed) as caught_secret:
        sign_l1_action(SecretStr(raw.hex()[:10]), action, 1, HyperliquidNetwork.TESTNET)
    secret_text = str(caught_secret.value) + repr(caught_secret.value)
    assert raw.hex()[:10] not in secret_text


def test_wrong_length_key_is_rejected() -> None:
    action = cancel_action([{"asset_index": 0, "oid": 1}])
    with pytest.raises(ValidationFailed, match="signing key is invalid"):
        sign_l1_action(b"\x01" * 31, action, 1, HyperliquidNetwork.TESTNET)
    with pytest.raises(ValidationFailed, match="signing key is invalid"):
        sign_l1_action(b"\x01" * 33, action, 1, HyperliquidNetwork.TESTNET)
    with pytest.raises(ValidationFailed, match="signing key is invalid"):
        sign_l1_action(SecretStr("ab" * 16), action, 1, HyperliquidNetwork.TESTNET)


@pytest.mark.parametrize("bad", [1.5, "1.5", 1, None])
def test_non_decimal_price_or_size_is_rejected(bad: object) -> None:
    with pytest.raises(ValidationFailed):
        order_wire(0, True, bad, Decimal("1"), False, "Gtc")  # type: ignore[arg-type]
    with pytest.raises(ValidationFailed):
        order_wire(0, True, Decimal("1"), bad, False, "Gtc")  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", [Decimal("NaN"), Decimal("Infinity"), Decimal("-Infinity")])
def test_non_finite_price_or_size_is_rejected(bad: Decimal) -> None:
    with pytest.raises(ValidationFailed):
        order_wire(0, True, bad, Decimal("1"), False, "Gtc")
    with pytest.raises(ValidationFailed):
        order_wire(0, True, Decimal("1"), bad, False, "Gtc")


def test_changing_any_single_action_field_changes_the_hash() -> None:
    order = order_action(
        [order_wire(0, True, Decimal("1.5"), Decimal("0.01"), False, "Gtc", "0x" + "11" * 16)]
    )
    base = action_hash(order, 7)
    client = "0x" + "11" * 16
    other = "0x" + "22" * 16
    changed_orders = [
        order_action([order_wire(1, True, Decimal("1.5"), Decimal("0.01"), False, "Gtc", client)]),
        order_action([order_wire(0, False, Decimal("1.5"), Decimal("0.01"), False, "Gtc", client)]),
        order_action([order_wire(0, True, Decimal("1.6"), Decimal("0.01"), False, "Gtc", client)]),
        order_action([order_wire(0, True, Decimal("1.5"), Decimal("0.02"), False, "Gtc", client)]),
        order_action([order_wire(0, True, Decimal("1.5"), Decimal("0.01"), True, "Gtc", client)]),
        order_action([order_wire(0, True, Decimal("1.5"), Decimal("0.01"), False, "Ioc", client)]),
        order_action([order_wire(0, True, Decimal("1.5"), Decimal("0.01"), False, "Gtc", other)]),
        order_action(
            [order_wire(0, True, Decimal("1.5"), Decimal("0.01"), False, "Gtc", client)],
            "normalTpsl",
        ),
    ]
    for changed in changed_orders:
        assert action_hash(changed, 7) != base
    cancel = cancel_action([{"asset_index": 0, "oid": 1}])
    cancel_hash = action_hash(cancel, 7)
    assert action_hash(cancel_action([{"asset_index": 1, "oid": 1}]), 7) != cancel_hash
    assert action_hash(cancel_action([{"asset_index": 0, "oid": 2}]), 7) != cancel_hash
    by_cloid = cancel_by_cloid_action([{"asset_index": 0, "client_id": "0x" + "11" * 16}])
    cloid_hash = action_hash(by_cloid, 7)
    assert (
        action_hash(cancel_by_cloid_action([{"asset_index": 1, "client_id": "0x" + "11" * 16}]), 7)
        != cloid_hash
    )
    assert (
        action_hash(cancel_by_cloid_action([{"asset_index": 0, "client_id": "0x" + "22" * 16}]), 7)
        != cloid_hash
    )
    assert action_hash(order, 8) != base
    vault = "0x" + hashlib.sha256(b"throwaway-vault-address").hexdigest()[:40]
    assert action_hash(order, 7, vault) != base
    assert action_hash(order, 7, None, 9) != base


def test_signature_hex_matches_minimal_hex_when_r_has_leading_zeros() -> None:
    action = cancel_action([{"asset_index": 0, "oid": 1}])
    found = False
    for index in range(80):
        key = hashlib.sha256(f"throwaway-leading-zero-{index}".encode()).digest()
        signed = sign_l1_action(key, action, index + 1, HyperliquidNetwork.TESTNET)
        r_value = int(str(signed["r"]), 16)
        s_value = int(str(signed["s"]), 16)
        assert signed["r"] == hex(r_value)
        assert signed["s"] == hex(s_value)
        # A leading zero nibble means the 32-byte form starts with 00.
        if r_value < 1 << 252:
            assert len(str(signed["r"])) < 66
            found = True
            break
    assert found


@pytest.mark.parametrize(
    "bad",
    [
        1.5,
        Decimal("1.5"),
        None,
        b"\x01",
        2**64,
        {"type": "cancel", "cancels": [{"a": 0, "o": None}]},
    ],
)
def test_invalid_action_values_are_rejected(bad: object) -> None:
    with pytest.raises(ValidationFailed, match="action is invalid"):
        action_hash(bad, 1)


@pytest.mark.parametrize("bad", [Decimal("0"), Decimal("-1"), Decimal("-0")])
def test_non_positive_price_or_size_is_rejected(bad: Decimal) -> None:
    with pytest.raises(ValidationFailed, match="price must be greater than zero"):
        order_wire(0, True, bad, Decimal("1"), False, "Gtc")
    with pytest.raises(ValidationFailed, match="size must be greater than zero"):
        order_wire(0, True, Decimal("1"), bad, False, "Gtc")


def test_empty_order_and_cancel_lists_are_rejected() -> None:
    with pytest.raises(ValidationFailed, match="orders must not be empty"):
        order_action([])
    with pytest.raises(ValidationFailed, match="cancels must not be empty"):
        cancel_action([])
    with pytest.raises(ValidationFailed, match="cancels must not be empty"):
        cancel_by_cloid_action([])


def test_uppercase_client_id_matches_lowercase_action_hash_and_signature() -> None:
    lower = "0x" + "ab" * 16
    upper = "0x" + "AB" * 16
    key = hashlib.sha256(b"throwaway-client-id-case").digest()
    lower_order = order_action(
        [order_wire(0, True, Decimal("1.5"), Decimal("0.01"), False, "Gtc", lower)]
    )
    upper_order = order_action(
        [order_wire(0, True, Decimal("1.5"), Decimal("0.01"), False, "Gtc", upper)]
    )
    _same_action(upper_order, lower_order)
    assert action_hash(upper_order, 3) == action_hash(lower_order, 3)
    assert sign_l1_action(key, upper_order, 3, HyperliquidNetwork.MAINNET) == sign_l1_action(
        key, lower_order, 3, HyperliquidNetwork.MAINNET
    )
    lower_cancel = cancel_by_cloid_action([{"asset_index": 1, "client_id": lower}])
    upper_cancel = cancel_by_cloid_action([{"asset_index": 1, "client_id": upper}])
    _same_action(upper_cancel, lower_cancel)
    assert action_hash(upper_cancel, 3) == action_hash(lower_cancel, 3)
    assert sign_l1_action(key, upper_cancel, 3, HyperliquidNetwork.TESTNET) == sign_l1_action(
        key, lower_cancel, 3, HyperliquidNetwork.TESTNET
    )
    with pytest.raises(ValidationFailed, match="client id is invalid"):
        order_wire(0, True, Decimal("1"), Decimal("1"), False, "Gtc", "0X" + "ab" * 16)
