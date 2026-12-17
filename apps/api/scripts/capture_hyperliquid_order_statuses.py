"""Record testnet orderStatus responses for one canceled order and one rejected order.

The application never imports this. CI never runs this script. No orders, no
signing, no mainnet, and no private key. The only URL it will call is the
testnet info endpoint. Raw responses stay in apps/api/captures_raw, which is
not committed. Sanitized copies are added beside the existing account fixtures.
Existing fixture files and existing manifest entries are left unchanged.
"""

import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Dev script only. Lets `python scripts/capture_hyperliquid_order_statuses.py`
# work from apps/api without PYTHONPATH. The path comes from this file.
_API_ROOT = Path(__file__).resolve().parents[1]
_SRC = _API_ROOT / "src"
_SCRIPTS = Path(__file__).resolve().parent
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import capture_hyperliquid_account as account_capture  # noqa: E402
import httpx  # noqa: E402
from pydantic import ValidationError  # noqa: E402

from pluri_api.settings import HyperliquidTestnetMasterAddress  # noqa: E402

CANCELED_NAME = "orderStatus_canceled_oid"
REJECTED_NAME = "orderStatus_rejected_oid"
_ALLOWED_NAMES = frozenset({CANCELED_NAME, REJECTED_NAME})
PAUSE_SECONDS = 2
TIMEOUT_SECONDS = 10.0
RAW_DIR = _API_ROOT / "captures_raw"
FIXTURE_DIR = _API_ROOT / "tests" / "fixtures" / "hyperliquid" / "testnet_account"


def is_canceled_status(status: str) -> bool:
    """Canceled spellings the account parser already accepts.

    The recorded venue text is lowercase "canceled", which does not end with
    "Canceled". "scheduledCancel" and any status ending in "Canceled" count too.
    """
    return status == "canceled" or status == "scheduledCancel" or status.endswith("Canceled")


def is_rejected_status(status: str) -> bool:
    """A status ending in "Rejected", plus the exact text "rejected"."""
    return status == "rejected" or status.endswith("Rejected")


def select_status_oids(payload: Any) -> dict[str, Any]:
    """First canceled oid and first rejected oid, in list order. Missing kinds are omitted."""
    chosen: dict[str, Any] = {}
    if not isinstance(payload, list):
        return chosen
    for item in payload:
        if not isinstance(item, dict):
            continue
        status = item.get("status")
        order = item.get("order")
        if not isinstance(status, str) or not isinstance(order, dict):
            continue
        oid = order.get("oid")
        if oid is None or oid == "":
            continue
        if CANCELED_NAME not in chosen and is_canceled_status(status):
            chosen[CANCELED_NAME] = oid
        if REJECTED_NAME not in chosen and is_rejected_status(status):
            chosen[REJECTED_NAME] = oid
        if len(chosen) == 2:
            break
    return chosen


def render_status_capture(
    payload: Any,
    body: dict[str, Any],
    master: str,
) -> tuple[str, dict[str, Any]]:
    """Sanitize one response and its request body. No agent list is available here.

    A non-master address uses the existing sanitizer's "other" fake. Hashes use
    the same hash fake. Order ids are left as they are.
    """
    sanitized_payload = account_capture.sanitize_account_payload(payload, master, set())
    sanitized_body = account_capture.sanitize_account_payload(body, master, set())
    if not isinstance(sanitized_body, dict):
        raise account_capture.SanitizedOutputRefused("refusing to write sanitized output")
    text = json.dumps(sanitized_payload, indent=2) + "\n"
    return text, sanitized_body


def write_status_captures(
    directory: Path,
    files: list[tuple[str, str]],
    entries: list[dict[str, Any]],
    master: str,
) -> None:
    """Add the new files and manifest entries. Existing entries are not edited."""
    for name, _text in files:
        if name not in _ALLOWED_NAMES:
            raise account_capture.SanitizedOutputRefused("refusing to write sanitized output")
    manifest_path = directory / "manifest.json"
    original = json.loads(manifest_path.read_text(encoding="utf-8"))
    captures = original["captures"]
    if not isinstance(captures, list):
        raise account_capture.SanitizedOutputRefused("refusing to write sanitized output")
    updated = {"captures": [*captures, *entries]}
    manifest_text = json.dumps(updated, indent=2) + "\n"
    combined = "".join(text for _name, text in files) + manifest_text
    if account_capture.final_guard_finds_secret(combined, master):
        raise account_capture.SanitizedOutputRefused("refusing to write sanitized output")
    directory.mkdir(parents=True, exist_ok=True)
    for name, text in files:
        (directory / f"{name}.json").write_text(text, encoding="utf-8")
    manifest_path.write_text(manifest_text, encoding="utf-8")


def _load_master() -> str:
    try:
        return HyperliquidTestnetMasterAddress().hl_testnet_master_address
    except ValidationError:
        print("could not load the testnet master address")
        raise SystemExit(1) from None
    except Exception:
        print("could not load the testnet master address")
        raise SystemExit(1) from None


def _capture(
    client: httpx.Client, body: dict[str, Any]
) -> tuple[int | None, Any, bytes | None, bool]:
    account_capture._require_allowed(account_capture.TESTNET_INFO_URL)
    try:
        response = client.post(account_capture.TESTNET_INFO_URL, json=body)
    except httpx.HTTPError:
        payload, wrapped = account_capture.interpret_response(None, None)
        return None, payload, None, wrapped
    payload, wrapped = account_capture.interpret_response(response.status_code, response.content)
    return response.status_code, payload, response.content, wrapped


def main() -> None:
    if len(sys.argv) > 1:
        raise SystemExit("this script takes no arguments")
    master = _load_master()
    history_body = {"type": "historicalOrders", "user": master}
    with httpx.Client(timeout=TIMEOUT_SECONDS, follow_redirects=False) as client:
        status, payload, raw, wrapped = _capture(client, history_body)
        account_capture._write_raw(
            RAW_DIR / "historicalOrders_for_status.json",
            raw,
            payload,
            wrapped,
        )
        print(f"historicalOrders: HTTP {status}, {account_capture.item_count(payload)} items")
        if wrapped or not isinstance(payload, list):
            print("historicalOrders could not be read")
            return
        chosen = select_status_oids(payload)
        captured: list[tuple[str, dict[str, Any], int | None, Any, bool]] = []
        for name in (CANCELED_NAME, REJECTED_NAME):
            oid = chosen.get(name)
            if oid is None:
                kind = "canceled" if name == CANCELED_NAME else "rejected"
                print(f"{kind} status not found")
                continue
            time.sleep(PAUSE_SECONDS)
            body = account_capture.order_status_body(master, oid)
            one_status, one_payload, one_raw, one_wrapped = _capture(client, body)
            account_capture._write_raw(RAW_DIR / f"{name}.json", one_raw, one_payload, one_wrapped)
            count = account_capture.item_count(one_payload)
            print(f"{name}: HTTP {one_status}, {count} items")
            if one_wrapped:
                print(f"{name} could not be read")
                continue
            captured.append((name, body, one_status, one_payload, one_wrapped))
    if not captured:
        return
    rendered: list[tuple[str, str]] = []
    entries: list[dict[str, Any]] = []
    captured_at = datetime.now(UTC).isoformat()
    for name, body, one_status, one_payload, one_wrapped in captured:
        text, sanitized_body = render_status_capture(one_payload, body, master)
        rendered.append((name, text))
        entries.append(
            account_capture.manifest_entry(
                name,
                sanitized_body,
                one_status,
                captured_at,
                one_payload,
                one_wrapped,
            )
        )
    try:
        write_status_captures(FIXTURE_DIR, rendered, entries, master)
    except account_capture.SanitizedOutputRefused:
        print("refusing to write sanitized files")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
