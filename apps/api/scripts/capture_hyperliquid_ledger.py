"""Record public Hyperliquid testnet ledger and staking responses. The application never imports this.

No orders, no signing, no mainnet, and no private key. CI never runs this script.
The only URL it will call is the testnet info endpoint. Raw responses stay in
apps/api/captures_raw/ledger, which is not committed. Sanitized copies go into
the test fixtures only after the independent final guard accepts them.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

# Dev script only. Lets `python scripts/capture_hyperliquid_ledger.py` work from
# apps/api without PYTHONPATH. The path comes from this file, not the working directory.
_API_ROOT = Path(__file__).resolve().parents[1]
_ACCOUNT_SCRIPT = Path(__file__).resolve().parent / "capture_hyperliquid_account.py"
_SPEC = importlib.util.spec_from_file_location(
    "capture_hyperliquid_account", _ACCOUNT_SCRIPT
)
assert _SPEC is not None and _SPEC.loader is not None
account_capture = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(account_capture)

PAUSE_SECONDS = 2
TIMEOUT_SECONDS = 10.0
RAW_DIR = _API_ROOT / "captures_raw" / "ledger"
FIXTURE_DIR = _API_ROOT / "tests" / "fixtures" / "hyperliquid" / "testnet_ledger"
_LEDGER_NAMES = frozenset(
    {"userNonFundingLedgerUpdates_all", "userNonFundingLedgerUpdates_30d"}
)
# VERIFY: userVaultEquities, delegations, delegatorSummary and delegatorHistory
# against the official Hyperliquid docs. A rejection or unexpected reply is saved
# and the script continues.
_FAKE_HASH = re.compile(r"(?i)0x0{60}([0-9a-fA-F]{4})")


def placeholder_hashes(value: Any) -> Any:
    """Replace sanitizer fake hashes with <hash-NNNN>. Walks keys and values."""
    if isinstance(value, str):
        return _FAKE_HASH.sub(lambda match: f"<hash-{match.group(1).lower()}>", value)
    if isinstance(value, list):
        return [placeholder_hashes(item) for item in value]
    if isinstance(value, dict):
        return {
            placeholder_hashes(key) if isinstance(key, str) else key: placeholder_hashes(item)
            for key, item in value.items()
        }
    return value


def ledger_requests(user: str, start_ms: int) -> list[tuple[str, dict[str, Any]]]:
    """Info bodies for the ledger capture. endTime is omitted so it defaults to now."""
    return [
        (
            "userNonFundingLedgerUpdates_all",
            {"type": "userNonFundingLedgerUpdates", "user": user, "startTime": 0},
        ),
        (
            "userNonFundingLedgerUpdates_30d",
            {
                "type": "userNonFundingLedgerUpdates",
                "user": user,
                "startTime": start_ms,
            },
        ),
        ("userVaultEquities", {"type": "userVaultEquities", "user": user}),
        ("delegations", {"type": "delegations", "user": user}),
        ("delegatorSummary", {"type": "delegatorSummary", "user": user}),
        ("delegatorHistory", {"type": "delegatorHistory", "user": user}),
    ]


def _ledger_items(payload: Any) -> list[dict[str, Any]] | None:
    if not isinstance(payload, list):
        return None
    items: list[dict[str, Any]] = []
    for item in payload:
        if not isinstance(item, dict):
            return None
        delta = item.get("delta")
        if not isinstance(delta, dict) or not isinstance(delta.get("type"), str):
            return None
        if not isinstance(item.get("time"), int):
            return None
        items.append(item)
    return items


def _time_order(times: list[int]) -> str:
    if len(times) <= 1:
        return "ascending"
    ascending = all(times[index] <= times[index + 1] for index in range(len(times) - 1))
    descending = all(times[index] >= times[index + 1] for index in range(len(times) - 1))
    if ascending:
        return "ascending"
    if descending:
        return "descending"
    return "mixed"


def ledger_summary(payload: Any) -> list[str]:
    """Safe ledger summary lines. Never includes addresses, hashes, or amounts."""
    items = _ledger_items(payload)
    if items is None:
        return ["shape: unexpected"]
    lines = [f"at-limit: {'yes' if len(items) == 500 else 'no'}"]
    counts: dict[str, int] = {}
    for item in items:
        kind = item["delta"]["type"]
        counts[kind] = counts.get(kind, 0) + 1
    if counts:
        rendered = ", ".join(f"{name} {counts[name]}" for name in sorted(counts))
        lines.append(f"delta types: {rendered}")
    else:
        lines.append("delta types: none")
    lines.append(f"order: {_time_order([item['time'] for item in items])}")
    return lines


def other_summary(payload: Any) -> list[str]:
    """Safe summary for vault and staking replies. Prints key names only."""
    if not isinstance(payload, list):
        return ["shape: unexpected"]
    if not payload:
        return []
    first = payload[0]
    if not isinstance(first, dict):
        return ["shape: unexpected"]
    keys = ", ".join(sorted(str(key) for key in first))
    return [f"keys: {keys}"]


def summary_lines(name: str, status: int | None, payload: Any) -> list[str]:
    lines = [f"{name}: HTTP {status}, {account_capture.item_count(payload)} items"]
    if name in _LEDGER_NAMES:
        lines.extend(ledger_summary(payload))
    else:
        lines.extend(other_summary(payload))
    return lines


def _capture_one(
    client: httpx.Client, body: dict[str, Any]
) -> tuple[int | None, Any, bytes | None, bool]:
    account_capture._require_allowed(account_capture.TESTNET_INFO_URL)
    try:
        response = client.post(account_capture.TESTNET_INFO_URL, json=body)
    except httpx.HTTPError:
        payload, wrapped = account_capture.interpret_response(None, None)
        return None, payload, None, wrapped
    payload, wrapped = account_capture.interpret_response(
        response.status_code, response.content
    )
    return response.status_code, payload, response.content, wrapped


def main() -> None:
    if len(sys.argv) > 1:
        raise SystemExit("this script takes no arguments")
    master = account_capture._load_master()
    start_ms = account_capture.start_time_ms(datetime.now(UTC))
    planned = ledger_requests(master, start_ms)
    captured: list[tuple[str, dict[str, Any], int | None, Any, bool]] = []
    with httpx.Client(timeout=TIMEOUT_SECONDS, follow_redirects=False) as client:
        for index, (name, body) in enumerate(planned):
            if index > 0:
                time.sleep(PAUSE_SECONDS)
            status, payload, raw, wrapped = _capture_one(client, body)
            account_capture._write_raw(RAW_DIR / f"{name}.json", raw, payload, wrapped)
            for line in summary_lines(name, status, payload):
                print(line)
            captured.append((name, body, status, payload, wrapped))

    names = [name for name, _, _, _, _ in captured]
    payloads = [payload for _, _, _, payload, _ in captured]
    bodies = [body for _, body, _, _, _ in captured]
    sanitized_payloads = placeholder_hashes(
        account_capture.sanitize_account_payload(payloads, master, set())
    )
    sanitized_bodies = account_capture.sanitize_account_payload(bodies, master, set())
    rendered = [json.dumps(payload, indent=2) + "\n" for payload in sanitized_payloads]
    captured_at = datetime.now(UTC).isoformat()
    manifest = {
        "captures": [
            account_capture.manifest_entry(name, body, status, captured_at, payload, wrapped)
            for name, body, status, payload, wrapped in zip(
                names,
                sanitized_bodies,
                [item[2] for item in captured],
                payloads,
                [item[4] for item in captured],
                strict=True,
            )
        ]
    }
    manifest_text = json.dumps(manifest, indent=2) + "\n"
    try:
        account_capture.write_sanitized_capture(
            FIXTURE_DIR,
            list(zip(names, rendered, strict=True)),
            manifest_text,
            master,
        )
    except account_capture.SanitizedOutputRefused:
        print("refusing to write sanitized files")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
