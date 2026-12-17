"""Record public Hyperliquid testnet account responses. The application never imports this.

No orders, no signing, no mainnet, and no private key. CI never runs this script.
The only URL it will call is the testnet info endpoint. Raw responses stay in
apps/api/captures_raw, which is not committed. Sanitized copies go into the test fixtures.
"""

import json
import re
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

# Dev script only. Lets `python scripts/capture_hyperliquid_account.py` work from
# apps/api without PYTHONPATH. The path comes from this file, not the working directory.
_API_ROOT = Path(__file__).resolve().parents[1]
_SRC = _API_ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import httpx  # noqa: E402
from pydantic import ValidationError  # noqa: E402

from pluri_api.settings import HyperliquidTestnetMasterAddress  # noqa: E402

TESTNET_INFO_URL = "https://api.hyperliquid-testnet.xyz/info"
ALLOWED_URLS = frozenset({TESTNET_INFO_URL})
TIMEOUT_SECONDS = 10.0
PAUSE_SECONDS = 2
RAW_DIR = _API_ROOT / "captures_raw"
FIXTURE_DIR = _API_ROOT / "tests" / "fixtures" / "hyperliquid" / "testnet_account"

_MASTER_FAKE = "0x" + ("1" * 40)
_AGENT_FAKE = "0x" + ("2" * 40)
# 0x, then 40 hex, or 0x then 64 hex. A shorter or longer run is left alone.
_TOKEN = re.compile(r"(?i)0x[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?(?![0-9a-fA-F])")
_FAKE_OTHER = re.compile(r"0x3{36}[0-9a-fA-F]{4}")
_FAKE_HASH = re.compile(r"0x0{60}[0-9a-fA-F]{4}")
# Independent of _TOKEN. Only the fake values we ourselves write.
_FAKE_VALUE = re.compile(
    r"(?i)0x(?:1{40}|2{40}|3{36}[0-9a-f]{4}|0{60}[0-9a-f]{4})(?![0-9a-f])"
)
# A run of 40 or more hex characters, with or without a 0x prefix.
_LONG_HEX = re.compile(r"(?i)(?<![0-9a-f])(?:0x)?[0-9a-f]{40,}(?![0-9a-f])")


class SanitizedOutputRefused(Exception):
    """Sanitized text still contains a real address or an unmapped hash."""


def _require_allowed(url: str) -> None:
    if url not in ALLOWED_URLS:
        raise SystemExit("refusing to run against a URL that is not allowlisted")


def start_time_ms(now: datetime) -> int:
    """Milliseconds for 30 days before now. now must be timezone-aware."""
    return int((now - timedelta(days=30)).timestamp() * 1000)


def account_requests(user: str, start_ms: int) -> list[tuple[str, dict[str, Any]]]:
    """Info bodies from the official docs. Optional fields such as dex and endTime are omitted.

    extraAgents is not on the current info-endpoint, perpetuals, or spot pages.
    This is the same body the agent check already sends. A rejection is saved and
    the script continues. userAbstraction is documented as type plus user.
    """
    user_only = (
        "clearinghouseState",
        "spotClearinghouseState",
        "openOrders",
        "frontendOpenOrders",
        "userFills",
        "historicalOrders",
        "userFees",
        "userRateLimit",
        "extraAgents",
        "subAccounts",
        "portfolio",
        "userAbstraction",
    )
    requests = [(name, {"type": name, "user": user}) for name in user_only]
    timed = (
        ("userFillsByTime", {"type": "userFillsByTime", "user": user, "startTime": start_ms}),
        ("userFunding", {"type": "userFunding", "user": user, "startTime": start_ms}),
    )
    # Keep the order from the task: fills by time after userFills, funding after historical orders.
    ordered = []
    timed_by_name = dict(timed)
    for name, body in requests:
        ordered.append((name, body))
        if name == "userFills":
            ordered.append(("userFillsByTime", timed_by_name["userFillsByTime"]))
        if name == "historicalOrders":
            ordered.append(("userFunding", timed_by_name["userFunding"]))
    return ordered


def _fake_other(counter: int) -> str:
    return "0x" + ("3" * 36) + f"{counter:04x}"


def _fake_hash(counter: int) -> str:
    return "0x" + ("0" * 60) + f"{counter:04x}"


class _Maps:
    def __init__(self, master: str, agents: set[str]) -> None:
        self.master = master.lower()
        self.agents = {item.lower() for item in agents}
        self.addresses: dict[str, str] = {}
        self.hashes: dict[str, str] = {}

    def replace(self, token: str) -> str:
        body = token[2:]
        key = token.lower()
        if len(body) == 64:
            if key not in self.hashes:
                self.hashes[key] = _fake_hash(len(self.hashes) + 1)
            return self.hashes[key]
        if key == self.master:
            return _MASTER_FAKE
        if key in self.agents:
            return _AGENT_FAKE
        if key not in self.addresses:
            self.addresses[key] = _fake_other(len(self.addresses) + 1)
        return self.addresses[key]


def _replace_text(text: str, maps: _Maps) -> str:
    return _TOKEN.sub(lambda match: maps.replace(match.group(0)), text)


def _sanitize(value: Any, maps: _Maps) -> Any:
    if isinstance(value, str):
        return _replace_text(value, maps)
    if isinstance(value, list):
        return [_sanitize(item, maps) for item in value]
    if isinstance(value, dict):
        return {_replace_text(str(key), maps): _sanitize(item, maps) for key, item in value.items()}
    return value


def sanitize_account_payload(payload: Any, master: str, agent_addresses: set[str]) -> Any:
    """Replace addresses and transaction hashes. Numbers, coins, and order ids stay."""
    return _sanitize(payload, _Maps(master, agent_addresses))


def agent_addresses_in(payload: Any, master: str) -> set[str]:
    """40-hex addresses in the extraAgents payload, other than the master address."""
    found: set[str] = set()

    def walk(value: Any) -> None:
        if isinstance(value, str):
            for match in _TOKEN.finditer(value):
                token = match.group(0)
                if len(token) == 42 and token.lower() != master.lower():
                    found.add(token.lower())
        elif isinstance(value, list):
            for item in value:
                walk(item)
        elif isinstance(value, dict):
            for item in value.values():
                walk(item)

    walk(payload)
    return found


def forbidden_tokens(text: str, master: str) -> list[str]:
    """Real master address, or any 40-hex or 64-hex token that is not one of our fakes."""
    master_lower = master.lower()
    bad: list[str] = []
    for match in _TOKEN.finditer(text):
        token = match.group(0)
        lower = token.lower()
        if len(token) == 66:
            if _FAKE_HASH.fullmatch(lower) is None:
                bad.append(token)
            continue
        if lower == master_lower or (
            lower not in {_MASTER_FAKE, _AGENT_FAKE} and _FAKE_OTHER.fullmatch(lower) is None
        ):
            bad.append(token)
    if re.search(re.escape(master), text, flags=re.IGNORECASE):
        bad.append(master)
    return bad


def final_guard_finds_secret(text: str, master: str) -> bool:
    """Last check before writing. Does not use the token regex.

    Fake values are removed first. What remains is flagged when it has a run of
    40 or more hex characters, or the real master address. The result is only
    true or false, so a refusal never carries the offending text.
    """
    cleaned = _FAKE_VALUE.sub("", text)
    if master and re.search(re.escape(master), cleaned, flags=re.IGNORECASE):
        return True
    return _LONG_HEX.search(cleaned) is not None


def write_sanitized_text(path: Path, text: str, master: str) -> None:
    if final_guard_finds_secret(text, master):
        raise SanitizedOutputRefused("refusing to write sanitized output")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _first_record(payload: Any) -> dict[str, Any] | None:
    if isinstance(payload, list) and payload and isinstance(payload[0], dict):
        return payload[0]
    return None


def _present(value: Any) -> bool:
    return value is not None and value != ""


def _records(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, list):
        return []
    return [item for item in payload if isinstance(item, dict)]


def order_status_body(user: str, oid: Any) -> dict[str, Any]:
    """Documented orderStatus body. oid is an order id or a client order id string."""
    return {"type": "orderStatus", "user": user, "oid": oid}


def order_status_queries(frontend_open_orders: Any, fills: Any) -> list[tuple[str, Any]]:
    """Lookups after the main requests.

    The first frontendOpenOrders row supplies the open oid, and its cloid when
    that value is present and not null. userFills then supplies up to three
    distinct oids, in the order they first appear. oid 1 is always requested
    and is expected to be unknown for this account.
    """
    queries: list[tuple[str, Any]] = []
    order = _first_record(frontend_open_orders)
    if order is not None and _present(order.get("oid")):
        queries.append(("orderStatus_open_oid", order["oid"]))
    if order is not None and _present(order.get("cloid")):
        queries.append(("orderStatus_open_cloid", order["cloid"]))
    seen: list[Any] = []
    for record in _records(fills):
        oid = record.get("oid")
        if not _present(oid) or oid in seen:
            continue
        seen.append(oid)
        if len(seen) == 3:
            break
    for index, oid in enumerate(seen, start=1):
        queries.append((f"orderStatus_filled_{index}", oid))
    queries.append(("orderStatus_unknown_oid", 1))
    return queries


def item_count(payload: Any) -> int:
    """List length, 1 for a normal object or string, 0 for null or a wrapper."""
    if payload is None:
        return 0
    if isinstance(payload, list):
        return len(payload)
    if isinstance(payload, str):
        return 1
    if isinstance(payload, dict):
        if "http_status" in payload:
            return 0
        return 1
    return 1


def _json_or_text(raw: bytes) -> Any:
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return raw.decode("utf-8", errors="replace")


def interpret_response(status: int | None, raw: bytes | None) -> tuple[Any, bool]:
    """Return the stored payload and whether it is a wrapper.

    A 200 response with valid JSON of any type is stored unchanged. Wrappers are
    only for failures, non-200 statuses, and 200 responses that are not JSON.
    """
    if status is None:
        return {"http_status": None, "body": "request failed"}, True
    body = raw or b""
    if status != 200:
        return {"http_status": status, "body": _json_or_text(body)}, True
    try:
        return json.loads(body.decode("utf-8")), False
    except (UnicodeDecodeError, json.JSONDecodeError):
        text = body.decode("utf-8", errors="replace")
        return {"http_status": status, "body": text, "not_json": True}, True


def _capture_one(
    client: httpx.Client, body: dict[str, Any]
) -> tuple[int | None, Any, bytes | None, bool]:
    _require_allowed(TESTNET_INFO_URL)
    try:
        response = client.post(TESTNET_INFO_URL, json=body)
    except httpx.HTTPError:
        payload, wrapped = interpret_response(None, None)
        return None, payload, None, wrapped
    payload, wrapped = interpret_response(response.status_code, response.content)
    return response.status_code, payload, response.content, wrapped


def _write_raw(path: Path, raw: bytes | None, payload: Any, wrapped: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not wrapped and raw is not None:
        path.write_bytes(raw)
        return
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def manifest_entry(
    name: str,
    body: dict[str, Any],
    status: int | None,
    captured_at: str,
    payload: Any,
    wrapped: bool,
) -> dict[str, Any]:
    return {
        "request_type": name,
        "request_body": body,
        "http_status": status,
        "captured_at": captured_at,
        "item_count": item_count(payload),
        "wrapped": wrapped,
        "file": f"{name}.json",
    }


def write_sanitized_capture(
    directory: Path,
    files: list[tuple[str, str]],
    manifest_text: str,
    master: str,
) -> None:
    """Write sanitized files only after the independent guard accepts them."""
    combined = "".join(text for _, text in files) + manifest_text
    if final_guard_finds_secret(combined, master):
        raise SanitizedOutputRefused("refusing to write sanitized output")
    directory.mkdir(parents=True, exist_ok=True)
    for name, text in files:
        (directory / f"{name}.json").write_text(text, encoding="utf-8")
    (directory / "manifest.json").write_text(manifest_text, encoding="utf-8")


def _load_master() -> str:
    try:
        return HyperliquidTestnetMasterAddress().hl_testnet_master_address
    except ValidationError as exc:
        print("could not load the testnet master address")
        print(exc)
        raise SystemExit(1) from None
    except Exception:
        print("could not load the testnet master address")
        raise SystemExit(1) from None


def main() -> None:
    if len(sys.argv) > 1:
        raise SystemExit("this script takes no arguments")
    master = _load_master()
    start_ms = start_time_ms(datetime.now(UTC))
    planned = account_requests(master, start_ms)
    captured: list[tuple[str, dict[str, Any], int | None, Any, bool]] = []
    with httpx.Client(timeout=TIMEOUT_SECONDS, follow_redirects=False) as client:
        for index, (name, body) in enumerate(planned):
            if index > 0:
                time.sleep(PAUSE_SECONDS)
            status, payload, raw, wrapped = _capture_one(client, body)
            _write_raw(RAW_DIR / f"{name}.json", raw, payload, wrapped)
            print(f"{name}: HTTP {status}, {item_count(payload)} items")
            captured.append((name, body, status, payload, wrapped))

        by_name = {name: payload for name, _, _, payload, _ in captured}
        follow_ups = order_status_queries(
            by_name.get("frontendOpenOrders"), by_name.get("userFills")
        )
        for name, oid in follow_ups:
            time.sleep(PAUSE_SECONDS)
            body = order_status_body(master, oid)
            status, payload, raw, wrapped = _capture_one(client, body)
            _write_raw(RAW_DIR / f"{name}.json", raw, payload, wrapped)
            print(f"{name}: HTTP {status}, {item_count(payload)} items")
            captured.append((name, body, status, payload, wrapped))

    agents = agent_addresses_in(by_name.get("extraAgents"), master)
    names = [name for name, _, _, _, _ in captured]
    payloads = [payload for _, _, _, payload, _ in captured]
    bodies = [body for _, body, _, _, _ in captured]
    sanitized_payloads = sanitize_account_payload(payloads, master, agents)
    sanitized_bodies = sanitize_account_payload(bodies, master, agents)
    rendered = [json.dumps(payload, indent=2) + "\n" for payload in sanitized_payloads]
    captured_at = datetime.now(UTC).isoformat()
    manifest = {
        "captures": [
            manifest_entry(name, body, status, captured_at, payload, wrapped)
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
        write_sanitized_capture(
            FIXTURE_DIR,
            list(zip(names, rendered, strict=True)),
            manifest_text,
            master,
        )
    except SanitizedOutputRefused:
        print("refusing to write sanitized files")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
