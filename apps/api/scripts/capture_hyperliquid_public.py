"""Record public Hyperliquid info responses. The application never imports this.

Sends no keys, signatures, wallet addresses, or account data. Needs no
environment variables. The only URLs it will call are the two info endpoints
below.
"""

import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx

TESTNET_INFO_URL = "https://api.hyperliquid-testnet.xyz/info"
MAINNET_INFO_URL = "https://api.hyperliquid.xyz/info"
ALLOWED_URLS = frozenset({TESTNET_INFO_URL, MAINNET_INFO_URL})
TIMEOUT_SECONDS = 10.0
PAUSE_SECONDS = 2

# One request at a time. Bodies are public market data only.
TESTNET_REQUESTS: tuple[tuple[str, dict[str, str]], ...] = (
    ("meta", {"type": "meta"}),
    ("meta_and_asset_ctxs", {"type": "metaAndAssetCtxs"}),
    ("all_mids", {"type": "allMids"}),
    ("l2_book_btc", {"type": "l2Book", "coin": "BTC"}),
    ("spot_meta", {"type": "spotMeta"}),
)
MAINNET_REQUESTS: tuple[tuple[str, dict[str, str]], ...] = (
    ("meta", {"type": "meta"}),
    ("spot_meta", {"type": "spotMeta"}),
)

FIXTURE_ROOT = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "hyperliquid"
NETWORKS: tuple[tuple[str, str, tuple[tuple[str, dict[str, str]], ...]], ...] = (
    ("testnet", TESTNET_INFO_URL, TESTNET_REQUESTS),
    ("mainnet", MAINNET_INFO_URL, MAINNET_REQUESTS),
)


def _require_allowed(url: str) -> None:
    if url not in ALLOWED_URLS:
        raise SystemExit(f"refusing to run against a URL that is not allowlisted: {url}")


def _capture_one(
    client: httpx.Client,
    url: str,
    output_dir: Path,
    network: str,
    name: str,
    body: dict[str, str],
) -> dict[str, object]:
    _require_allowed(url)
    captured_at = datetime.now(UTC)
    note = (
        f"recorded real response from the Hyperliquid {network}, captured on "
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
    target = output_dir / f"{name}.json"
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
    for _, url, _ in NETWORKS:
        _require_allowed(url)
    captures_by_network: dict[str, list[dict[str, object]]] = {}
    request_index = 0
    with httpx.Client(timeout=TIMEOUT_SECONDS, follow_redirects=False) as client:
        for network, url, requests in NETWORKS:
            output_dir = FIXTURE_ROOT / network
            output_dir.mkdir(parents=True, exist_ok=True)
            captures: list[dict[str, object]] = []
            for name, body in requests:
                if request_index > 0:
                    time.sleep(PAUSE_SECONDS)
                request_index += 1
                entry = _capture_one(client, url, output_dir, network, name, body)
                captures.append(entry)
                print(
                    f"{network}/{name}: HTTP {entry['http_status']} ({entry['byte_size']} bytes)"
                )
            captures_by_network[network] = captures
            (output_dir / "manifest.json").write_text(
                json.dumps({"captures": captures}, indent=2) + "\n",
                encoding="utf-8",
            )


if __name__ == "__main__":
    main()
