"""Place and cancel two tiny testnet BTC orders. Dry run unless --send is given.

The application never imports this. Testnet only. The key, addresses, raw
responses, and order ids are never printed.
"""

from __future__ import annotations

import asyncio
import secrets
import sys
from decimal import ROUND_UP, Decimal
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import httpx  # noqa: E402
from eth_account import Account  # noqa: E402
from eth_account.messages import encode_typed_data  # noqa: E402
from pydantic import ValidationError  # noqa: E402

from pluri_api.domain.enums import ExchangeEnvironment  # noqa: E402
from pluri_api.domain.errors import UnknownOutcome, ValidationFailed  # noqa: E402
from pluri_api.exchanges.hyperliquid.account import parse_order_status  # noqa: E402
from pluri_api.exchanges.hyperliquid.adapter import HyperliquidAdapter  # noqa: E402
from pluri_api.exchanges.hyperliquid.exchange_client import (  # noqa: E402
    TESTNET_EXCHANGE_URL,
    HyperliquidExchangeClient,
)
from pluri_api.exchanges.hyperliquid.exchange_responses import (  # noqa: E402
    Error,
    Filled,
    Resting,
    Waiting,
    parse_cancel_response,
    parse_order_response,
    safe_exchange_text,
)
from pluri_api.exchanges.hyperliquid.info_client import (  # noqa: E402
    INFO_URLS,
    HyperliquidInfoClient,
    HyperliquidNetwork,
)
from pluri_api.exchanges.hyperliquid.instruments import (  # noqa: E402
    HyperliquidPerpetual,
    PriceDirection,
    is_valid_price,
    is_valid_size,
    parse_universe,
    round_price,
)
from pluri_api.exchanges.hyperliquid.nonce import NonceManager  # noqa: E402
from pluri_api.exchanges.hyperliquid.signing import (  # noqa: E402
    action_hash,
    cancel_action,
    cancel_by_cloid_action,
    l1_typed_data,
    order_action,
    order_wire,
    sign_l1_action,
)
from pluri_api.exchanges.session import AdapterSession  # noqa: E402
from pluri_api.settings import HyperliquidTestnetSecrets  # noqa: E402

TESTNET_INFO_URL = "https://api.hyperliquid-testnet.xyz/info"
ALLOWED_URLS = frozenset({TESTNET_INFO_URL, TESTNET_EXCHANGE_URL})
_TARGET_NOTIONAL = Decimal("12")
_MIN_NOTIONAL = Decimal("11")
_PRICE_FRACTION = Decimal("0.7")


def wants_send(argv: list[str]) -> bool:
    """True only when the single extra argument is --send."""
    extra = argv[1:]
    if extra == []:
        return False
    if extra == ["--send"]:
        return True
    raise SystemExit("this script accepts only --send")


def choose_buy_price(mid: Decimal, sz_decimals: int) -> Decimal:
    """About 30 percent below the mid, rounded down to a valid price."""
    if not isinstance(mid, Decimal) or not mid.is_finite() or mid <= 0:
        raise ValidationFailed("mid price is invalid")
    price = round_price(mid * _PRICE_FRACTION, sz_decimals, PriceDirection.DOWN)
    if not is_valid_price(price, sz_decimals):
        raise ValidationFailed("buy price is invalid")
    return price


def choose_size(price: Decimal, sz_decimals: int) -> Decimal:
    """Size whose notional is about 12 dollars, rounded up to the lot size."""
    if not isinstance(price, Decimal) or not price.is_finite() or price <= 0:
        raise ValidationFailed("price is invalid")
    if isinstance(sz_decimals, bool) or not isinstance(sz_decimals, int) or sz_decimals < 0:
        raise ValidationFailed("sz_decimals is invalid")
    step = Decimal(1).scaleb(-sz_decimals)
    raw = _TARGET_NOTIONAL / price
    units = (raw / step).to_integral_value(rounding=ROUND_UP)
    size = units * step
    if size <= 0:
        size = step
    if not is_valid_size(size, sz_decimals):
        raise ValidationFailed("size is invalid")
    notional = size * price
    if notional < _MIN_NOTIONAL:
        raise ValidationFailed("notional is below the minimum")
    return size


def new_client_id() -> str:
    """0x plus 32 random hex characters."""
    return "0x" + secrets.token_hex(16)


def redact_addresses(text: str) -> str:
    return safe_exchange_text(text)


def _require_allowed(url: str) -> None:
    if url not in ALLOWED_URLS:
        raise SystemExit("refusing to run against a URL that is not allowlisted")


def _load_settings() -> HyperliquidTestnetSecrets:
    try:
        return HyperliquidTestnetSecrets()
    except (ValidationError, Exception):
        print("could not load testnet settings")
        raise SystemExit(1) from None


def _derived_address(settings: HyperliquidTestnetSecrets) -> str:
    try:
        return Account.from_key(settings.hl_testnet_agent_private_key.get_secret_value()).address
    except Exception:
        print("could not derive an address from the private key")
        raise SystemExit(1) from None


def _btc(universe: list[HyperliquidPerpetual]) -> HyperliquidPerpetual:
    for item in universe:
        if item.instrument.venue_symbol == "BTC":
            return item
    raise SystemExit("BTC is not in the universe")


def _mid(raw: object) -> Decimal:
    if not isinstance(raw, dict) or "BTC" not in raw or not isinstance(raw["BTC"], str):
        raise SystemExit("BTC mid price is missing")
    try:
        mid = Decimal(raw["BTC"])
    except Exception:
        raise SystemExit("BTC mid price is missing") from None
    if not mid.is_finite() or mid <= 0:
        raise SystemExit("BTC mid price is missing")
    return mid


def _signature_matches(
    private_key: str,
    action: dict[str, object],
    nonce: int,
    signature: dict,
) -> bool:
    digest = action_hash(action, nonce)
    typed = l1_typed_data(digest, HyperliquidNetwork.TESTNET)
    recovered = Account.recover_message(
        encode_typed_data(full_message=typed),
        vrs=(signature["v"], int(str(signature["r"]), 16), int(str(signature["s"]), 16)),
    )
    expected = Account.from_key(private_key).address
    return recovered.lower() == expected.lower()


def _print_plan(price: Decimal, size: Decimal) -> None:
    print("BTC")
    print("buy")
    print(price)
    print(size)
    print(price * size)
    print("Alo")
    print(2)


async def _lookup_status(
    adapter: HyperliquidAdapter,
    session: AdapterSession,
    instrument: object,
    venue_order_id: str,
) -> str:
    found = await adapter.get_order_by_venue_id(session, instrument, venue_order_id)
    if found is None:
        return "UNKNOWN"
    return found.status.value


async def _resolve_unknown(info: HyperliquidInfoClient, master: str, client_id: str) -> str:
    raw = await info.post_info("orderStatus", user=master, oid=client_id)
    parsed = parse_order_status(raw)
    if parsed.raw_status is None:
        return parsed.state.value
    return parsed.raw_status


async def _run(send: bool) -> None:
    settings = _load_settings()
    derived = _derived_address(settings)
    configured = settings.hl_testnet_agent_address
    matched = derived.lower() == configured.lower()
    print("MATCH" if matched else "MISMATCH")
    if not matched:
        raise SystemExit(1)

    _require_allowed(INFO_URLS[HyperliquidNetwork.TESTNET])
    _require_allowed(TESTNET_EXCHANGE_URL)

    http = httpx.AsyncClient(timeout=10.0, follow_redirects=False)
    info = HyperliquidInfoClient(HyperliquidNetwork.TESTNET, http)
    exchange = HyperliquidExchangeClient(HyperliquidNetwork.TESTNET)
    adapter = HyperliquidAdapter(
        HyperliquidNetwork.TESTNET,
        settings.hl_testnet_master_address,
        info,
    )
    session = AdapterSession(
        account_ref="testnet-live-check",
        exchange_code="hyperliquid",
        environment=ExchangeEnvironment.TESTNET,
        secrets={},
    )
    placed: list[tuple[str, int | None]] = []
    btc: HyperliquidPerpetual | None = None
    nonces = NonceManager()
    key = settings.hl_testnet_agent_private_key.get_secret_value()
    try:
        universe = parse_universe(await info.post_info("meta"))
        btc = _btc(universe)
        mid = _mid(await info.post_info("allMids"))
        price = choose_buy_price(mid, btc.sz_decimals)
        size = choose_size(price, btc.sz_decimals)
        signer = configured.lower()
        orders = []
        for _ in range(2):
            client_id = new_client_id()
            wire = order_wire(
                btc.asset_index,
                True,
                price,
                size,
                False,
                "Alo",
                client_id,
            )
            action = order_action([wire])
            nonce = nonces.next(signer)
            signature = sign_l1_action(key, action, nonce, HyperliquidNetwork.TESTNET)
            if not _signature_matches(key, action, nonce, signature):
                raise SystemExit("signature did not recover to the agent address")
            orders.append((client_id, action, nonce, signature))
        _print_plan(price, size)
        if not send:
            print("dry run, nothing sent")
            return

        first_id, first_action, first_nonce, first_sig = orders[0]
        await _place_lookup_cancel(
            exchange,
            adapter,
            session,
            info,
            btc,
            settings.hl_testnet_master_address,
            key,
            nonces,
            signer,
            first_id,
            first_action,
            first_nonce,
            first_sig,
            cancel_by_client=False,
            placed=placed,
        )
        second_id, second_action, second_nonce, second_sig = orders[1]
        await _place_lookup_cancel(
            exchange,
            adapter,
            session,
            info,
            btc,
            settings.hl_testnet_master_address,
            key,
            nonces,
            signer,
            second_id,
            second_action,
            second_nonce,
            second_sig,
            cancel_by_client=True,
            placed=placed,
        )
    finally:
        if btc is not None:
            for client_id, oid in placed:
                try:
                    await _cancel_placed(
                        exchange,
                        key,
                        nonces,
                        configured.lower(),
                        btc.asset_index,
                        client_id,
                        oid,
                    )
                except Exception:
                    print("cancel failed")
        await adapter.aclose()
        await exchange.aclose()
        await http.aclose()


async def _place_lookup_cancel(
    exchange: HyperliquidExchangeClient,
    adapter: HyperliquidAdapter,
    session: AdapterSession,
    info: HyperliquidInfoClient,
    btc: HyperliquidPerpetual,
    master: str,
    key: str,
    nonces: NonceManager,
    signer: str,
    client_id: str,
    action: dict[str, object],
    nonce: int,
    signature: dict,
    *,
    cancel_by_client: bool,
    placed: list[tuple[str, int | None]],
) -> None:
    oid: int | None = None
    try:
        raw = await exchange.post_action(action, nonce, signature)
        outcomes = parse_order_response(raw, 1)
        outcome = outcomes[0]
        if isinstance(outcome, Resting):
            print("RESTING")
            oid = outcome.oid
        elif isinstance(outcome, Filled):
            print("FILLED")
            oid = outcome.oid
        elif isinstance(outcome, Waiting):
            print("WAITING")
        elif isinstance(outcome, Error):
            print("ERROR")
            return
        else:
            raise UnknownOutcome("hyperliquid exchange outcome is unknown")
        placed.append((client_id, oid))
        if oid is not None:
            print(await _lookup_status(adapter, session, btc.instrument, str(oid)))
        await _cancel_placed(
            exchange,
            key,
            nonces,
            signer,
            btc.asset_index,
            client_id,
            None if cancel_by_client else oid,
        )
        placed.pop()
        if oid is not None:
            print(await _lookup_status(adapter, session, btc.instrument, str(oid)))
    except UnknownOutcome:
        print("UNKNOWN")
        print(await _resolve_unknown(info, master, client_id))
        if (client_id, oid) not in placed:
            placed.append((client_id, oid))
        raise SystemExit(1) from None


async def _cancel_placed(
    exchange: HyperliquidExchangeClient,
    key: str,
    nonces: NonceManager,
    signer: str,
    btc_index: int | None,
    client_id: str,
    oid: int | None,
) -> None:
    if btc_index is None:
        return
    if oid is None:
        action = cancel_by_cloid_action([{"asset_index": btc_index, "client_id": client_id}])
    else:
        action = cancel_action([{"asset_index": btc_index, "oid": oid}])
    nonce = nonces.next(signer)
    signature = sign_l1_action(key, action, nonce, HyperliquidNetwork.TESTNET)
    raw = await exchange.post_action(action, nonce, signature)
    outcomes = parse_cancel_response(raw, 1)
    if isinstance(outcomes[0], Error):
        print("CANCEL_ERROR")
    else:
        print("CANCELLED")


def main() -> None:
    send = wants_send(sys.argv)
    asyncio.run(_run(send))


if __name__ == "__main__":
    main()
