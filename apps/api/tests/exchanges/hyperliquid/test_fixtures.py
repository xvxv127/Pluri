"""Saved Hyperliquid public responses. This test never opens a network connection."""

import json
import re
from pathlib import Path

import pytest

FIXTURE_ROOT = Path(__file__).resolve().parents[2] / "fixtures" / "hyperliquid"
NETWORKS = ("testnet", "mainnet")
REQUIRED_FIELDS = (
    "request_body",
    "url",
    "http_status",
    "captured_at",
    "byte_size",
    "note",
)
# A 64-character hex run looks like a private key. Public fixtures must not contain one.
_KEY_LIKE = re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{64}(?![0-9a-fA-F])")


@pytest.mark.parametrize("network", NETWORKS)
def test_recorded_fixtures_are_json_and_contain_no_key_like_values(network: str) -> None:
    folder = FIXTURE_ROOT / network
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    captures = manifest["captures"]
    assert captures
    for entry in captures:
        for field in REQUIRED_FIELDS:
            assert field in entry
        filename = entry.get("file")
        if not filename:
            continue
        path = folder / filename
        assert path.is_file()
        text = path.read_text(encoding="utf-8")
        json.loads(text)
        assert _KEY_LIKE.search(text) is None


def test_testnet_account_fixtures_match_the_recorded_shapes() -> None:
    folder = FIXTURE_ROOT / "testnet_account"
    manifest_path = folder / "manifest.json"
    assert manifest_path.is_file()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    captures = manifest["captures"]
    assert captures
    names = [entry["file"] for entry in captures]
    on_disk = {path.name for path in folder.glob("*.json") if path.name != "manifest.json"}
    assert len(names) == len(set(names)) == 20
    assert set(names) == on_disk
    for entry in captures:
        assert entry.get("wrapped") is not True
        path = folder / entry["file"]
        assert path.is_file()
        json.loads(path.read_text(encoding="utf-8"))
    abstraction = json.loads((folder / "userAbstraction.json").read_text(encoding="utf-8"))
    assert isinstance(abstraction, str)
    sub_accounts = json.loads((folder / "subAccounts.json").read_text(encoding="utf-8"))
    assert sub_accounts is None


def test_fixtures_do_not_contain_a_made_up_master_address() -> None:
    master = "0x" + ("a1" * 20)
    for path in FIXTURE_ROOT.rglob("*"):
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        assert master.lower() not in text.lower()
