"""Check a Hyperliquid testnet API wallet key against its approved address.

The application never imports this. It does not place orders and it does not
sign exchange actions. The only URL it will call is the testnet info endpoint.
"""

import sys
from pathlib import Path

# Dev script only. Lets `python scripts/verify_hyperliquid_agent.py` work from
# apps/api without PYTHONPATH. The path comes from this file, not the working directory.
_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import httpx  # noqa: E402
from eth_account import Account  # noqa: E402
from pydantic import ValidationError  # noqa: E402

from pluri_api.settings import HyperliquidTestnetSecrets  # noqa: E402

TESTNET_INFO_URL = "https://api.hyperliquid-testnet.xyz/info"
ALLOWED_URLS = frozenset({TESTNET_INFO_URL})
TIMEOUT_SECONDS = 10.0


def _require_allowed(url: str) -> None:
    if url not in ALLOWED_URLS:
        raise SystemExit("refusing to run against a URL that is not allowlisted")


def derive_agent_address(private_key: str) -> str:
    """Return the address for this key. The key is not printed."""
    return Account.from_key(private_key).address


def _load_settings() -> HyperliquidTestnetSecrets:
    try:
        return HyperliquidTestnetSecrets()
    except ValidationError as exc:
        print("could not load testnet settings")
        print(exc)
        raise SystemExit(1) from None
    except Exception:
        print("could not load testnet settings")
        raise SystemExit(1) from None


def _derived_address(settings: HyperliquidTestnetSecrets) -> str:
    private_key = settings.hl_testnet_agent_private_key.get_secret_value()
    try:
        return derive_agent_address(private_key)
    except Exception:
        print("could not derive an address from the private key")
        raise SystemExit(1) from None


def main() -> None:
    if len(sys.argv) > 1:
        raise SystemExit("this script takes no arguments")
    settings = _load_settings()
    derived = _derived_address(settings)
    configured = settings.hl_testnet_agent_address
    mismatch = derived.lower() != configured.lower()
    print(derived)
    print(configured)
    print("MISMATCH" if mismatch else "MATCH")

    url = TESTNET_INFO_URL
    _require_allowed(url)
    try:
        with httpx.Client(timeout=TIMEOUT_SECONDS, follow_redirects=False) as client:
            response = client.post(
                url,
                json={"type": "extraAgents", "user": settings.hl_testnet_master_address},
            )
    except httpx.HTTPError:
        print("request failed")
        raise SystemExit(1) from None

    print(response.status_code)
    print(response.text)
    if response.status_code != 200:
        raise SystemExit(1)
    if configured.lower() in response.text.lower():
        print("agent address appears in the response")
    else:
        print("agent address does not appear in the response")
    if mismatch:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
