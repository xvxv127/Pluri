"""Record public Hyperliquid testnet responses. The application never imports this.

Sends no keys, signatures, wallet addresses, or account data. Needs no
environment variables. The only URL it will call is the testnet info endpoint.
"""

import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx

TESTNET_INFO_URL = "https://api.hyperliquid-testnet.xyz/info"
ALLOWED_URLS = frozenset({TESTNET_INFO_URL})
TIMEOUT_SECONDS = 10.0
PAUSE_SECONDS = 2

# One request at a time, in this order. Bodies are public market data only.
REQUESTS: tuple[tuple[str, dict[str, str]], ...] = (
    ("meta", {"type": "meta"}),
    ("meta_and_asset_ctxs", {"type": "metaAndAssetCtxs"}),
    ("all_mids", {"type": "allMids"}),
    ("l2_book_btc", {"type": "l2Book", "coin": "BTC"}),
)

OUTPUT_DIR = (
    Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "hyperliquid" / "testnet"
)


def _require_allowed(url: str) -> None:
    if url not in ALLOWED_URLS:
        raise SystemExit(f"refusing to run against a URL that is not allowlisted: {url}")


def _capture_one(
    client: httpx.Client,
    url: str,
    name: str,
    body: dict[str, str],
) -> dict[str, object]:
    _require_allowed(url)
    captured_at = datetime.now(UTC)
    note = (
        "recorded real response from the Hyperliquid testnet, captured on "
        f"{captured_at.date().isoformat()}"
    )
    entry: dict[str, object] = {
        "name": name,
        "request_body": body,
        "url": url,
        "http_status": None,
        "captured_at": captured_at.isoformat(),
        "byte_size": 0,
        "note": note,
    }
    target = OUTPUT_DIR / f"{name}.json"
    if target.exists():
        target.unlink()
    try:
        response = client.post(url, json=body)
    except httpx.HTTPError as exc:
        error_body = str(exc).encode("utf-8")
        entry["byte_size"] = len(error_body)
        entry["body"] = error_body.decode("utf-8")
        return entry
    raw = response.content
    entry["http_status"] = response.status_code
    entry["byte_size"] = len(raw)
    if response.status_code != 200:
        entry["body"] = raw.decode("utf-8", errors="replace")
        return entry
    target.write_bytes(raw)
    entry["file"] = target.name
    return entry


def main() -> None:
    if len(sys.argv) > 1:
        raise SystemExit("this script takes no arguments")
    url = TESTNET_INFO_URL
    _require_allowed(url)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    captures: list[dict[str, object]] = []
    with httpx.Client(timeout=TIMEOUT_SECONDS, follow_redirects=False) as client:
        for index, (name, body) in enumerate(REQUESTS):
            if index > 0:
                time.sleep(PAUSE_SECONDS)
            entry = _capture_one(client, url, name, body)
            captures.append(entry)
            print(f"{name}: HTTP {entry['http_status']} ({entry['byte_size']} bytes)")
    manifest = {"captures": captures}
    (OUTPUT_DIR / "manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
