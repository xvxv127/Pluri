"""Saved Hyperliquid testnet responses. This test never opens a network connection."""

import json
import re
from pathlib import Path

FIXTURE_DIR = Path(__file__).resolve().parents[2] / "fixtures" / "hyperliquid" / "testnet"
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


def test_recorded_fixtures_are_json_and_contain_no_key_like_values() -> None:
    manifest = json.loads((FIXTURE_DIR / "manifest.json").read_text(encoding="utf-8"))
    captures = manifest["captures"]
    assert captures
    for entry in captures:
        for field in REQUIRED_FIELDS:
            assert field in entry
        filename = entry.get("file")
        if not filename:
            continue
        path = FIXTURE_DIR / filename
        assert path.is_file()
        text = path.read_text(encoding="utf-8")
        json.loads(text)
        assert _KEY_LIKE.search(text) is None
