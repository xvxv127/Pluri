"""Place and cancel two tiny testnet BTC orders. Dry run unless --send is given.

The application never imports this. Testnet only. The key, addresses, raw
responses, and order ids are never printed.
"""

from __future__ import annotations

import asyncio
import secrets
import sys
from collections.abc import Callable
from decimal import ROUND_UP, Decimal
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import httpx  # noqa: E402
from eth_account import Account  # noqa: E402
from eth_account.messages import encode_typed_data  # noqa: E402
from pydantic import SecretStr, ValidationError  # noqa: E402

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
Output = Callable[[object], None]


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


def _load_settings(output: Output) -> HyperliquidTestnetSecrets:
    try:
        return HyperliquidTestnetSecrets()
    except (ValidationError, Exception):
        output("could not load testnet settings")
        raise SystemExit(1) from None


def _derived_address(settings: HyperliquidTestnetSecrets, output: Output) -> str:
    try:
        secret = settings.hl_testnet_agent_private_key
        return Account.from_key(secret.get_secret_value()).address
    except Exception:
        output("could not derive an address from the private key")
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
    action: dict[str, object],
    nonce: int,
    signature: dict[str, str | int],
    agent_address: str,
) -> bool:
    digest = action_hash(action, nonce)
    typed = l1_typed_data(digest, HyperliquidNetwork.TESTNET)
    recovered = Account.recover_message(
        encode_typed_data(full_message=typed),
        vrs=(signature["v"], int(str(signature["r"]), 16), int(str(signature["s"]), 16)),
    )
    return recovered.lower() == agent_address.lower()


def _print_plan(output: Output, price: Decimal, size: Decimal) -> None:
    output("BTC")
    output("buy")
    output(price)
    output(size)
    output(price * size)
    output("Alo")
    output(2)


def _http_client(transport: httpx.AsyncBaseTransport | None) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=transport, timeout=10.0, follow_redirects=False)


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


def _sign_now(
    secret: SecretStr,
    action: dict[str, object],
    nonces: NonceManager,
    signer: str,
    agent_address: str,
    output: Output,
) -> tuple[int, dict[str, str | int]]:
    nonce = nonces.next(signer)
    signature = sign_l1_action(secret, action, nonce, HyperliquidNetwork.TESTNET)
    if not _signature_matches(action, nonce, signature, agent_address):
        output("signature did not recover to the agent address")
        raise SystemExit(1)
    return nonce, signature


async def _run(
    send: bool,
    *,
    settings: HyperliquidTestnetSecrets | None = None,
    output: Output | None = None,
    info_transport: httpx.AsyncBaseTransport | None = None,
    exchange_transport: httpx.AsyncBaseTransport | None = None,
) -> None:
    emit = print if output is None else output
    loaded = _load_settings(emit) if settings is None else settings
    derived = _derived_address(loaded, emit)
    configured = loaded.hl_testnet_agent_address
    matched = derived.lower() == configured.lower()
    emit("MATCH" if matched else "MISMATCH")
    if not matched:
        raise SystemExit(1)

    _require_allowed(INFO_URLS[HyperliquidNetwork.TESTNET])
    _require_allowed(TESTNET_EXCHANGE_URL)

    http = _http_client(info_transport)
    info = HyperliquidInfoClient(HyperliquidNetwork.TESTNET, http)
    exchange = HyperliquidExchangeClient(
        HyperliquidNetwork.TESTNET,
        transport=exchange_transport,
    )
    adapter = HyperliquidAdapter(
        HyperliquidNetwork.TESTNET,
        loaded.hl_testnet_master_address,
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
    secret = loaded.hl_testnet_agent_private_key
    try:
        universe = parse_universe(await info.post_info("meta"))
        btc = _btc(universe)
        mid = _mid(await info.post_info("allMids"))
        price = choose_buy_price(mid, btc.sz_decimals)
        size = choose_size(price, btc.sz_decimals)
        signer = configured.lower()
        orders: list[tuple[str, dict[str, object]]] = []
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
            orders.append((client_id, order_action([wire])))
        if not send:
            for _client_id, action in orders:
                _sign_now(secret, action, nonces, signer, configured, emit)
            _print_plan(emit, price, size)
            emit("dry run, nothing sent")
            return

        _print_plan(emit, price, size)
        first_id, first_action = orders[0]
        await _place_lookup_cancel(
            exchange,
            adapter,
            session,
            info,
            btc,
            loaded.hl_testnet_master_address,
            secret,
            nonces,
            signer,
            configured,
            emit,
            first_id,
            first_action,
            cancel_by_client=False,
            placed=placed,
        )
        second_id, second_action = orders[1]
        await _place_lookup_cancel(
            exchange,
            adapter,
            session,
            info,
            btc,
            loaded.hl_testnet_master_address,
            secret,
            nonces,
            signer,
            configured,
            emit,
            second_id,
            second_action,
            cancel_by_client=True,
            placed=placed,
        )
    finally:
        if btc is not None:
            for client_id, oid in list(placed):
                try:
                    await _cancel_placed(
                        exchange,
                        secret,
                        nonces,
                        configured.lower(),
                        configured,
                        emit,
                        btc.asset_index,
                        client_id,
                        oid,
                    )
                except (Exception, SystemExit):
                    emit("CANCEL FAILED")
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
    secret: SecretStr,
    nonces: NonceManager,
    signer: str,
    agent_address: str,
    output: Output,
    client_id: str,
    action: dict[str, object],
    *,
    cancel_by_client: bool,
    placed: list[tuple[str, int | None]],
) -> None:
    oid: int | None = None
    try:
        nonce, signature = _sign_now(secret, action, nonces, signer, agent_address, output)
        raw = await exchange.post_action(action, nonce, signature)
        outcomes = parse_order_response(raw, 1)
        outcome = outcomes[0]
        reply_cloid: str | None = None
        if isinstance(outcome, Resting):
            output("RESTING")
            oid = outcome.oid
            reply_cloid = outcome.cloid
        elif isinstance(outcome, Filled):
            output("FILLED")
            oid = outcome.oid
            reply_cloid = outcome.cloid
        elif isinstance(outcome, Waiting):
            output("WAITING")
        elif isinstance(outcome, Error):
            output("ERROR")
            return
        else:
            raise UnknownOutcome("hyperliquid exchange outcome is unknown")
        placed.append((client_id, oid))
        if reply_cloid is not None and reply_cloid.lower() != client_id.lower():
            output("CLOID_MISMATCH")
            if oid is not None:
                cancelled = await _cancel_placed(
                    exchange,
                    secret,
                    nonces,
                    signer,
                    agent_address,
                    output,
                    btc.asset_index,
                    client_id,
                    oid,
                )
                if cancelled:
                    placed[:] = [item for item in placed if item[0] != client_id]
            raise SystemExit(1)
        if oid is not None:
            output(await _lookup_status(adapter, session, btc.instrument, str(oid)))
        cancelled = await _cancel_placed(
            exchange,
            secret,
            nonces,
            signer,
            agent_address,
            output,
            btc.asset_index,
            client_id,
            None if cancel_by_client else oid,
        )
        if cancelled:
            placed[:] = [item for item in placed if item[0] != client_id]
        if oid is not None:
            output(await _lookup_status(adapter, session, btc.instrument, str(oid)))
    except UnknownOutcome:
        if (client_id, oid) not in placed:
            placed.append((client_id, oid))
        output("UNKNOWN")
        try:
            output(await _resolve_unknown(info, master, client_id))
        except SystemExit:
            raise
        except Exception:
            output("LOOKUP FAILED")
        raise SystemExit(1) from None


async def _cancel_placed(
    exchange: HyperliquidExchangeClient,
    secret: SecretStr,
    nonces: NonceManager,
    signer: str,
    agent_address: str,
    output: Output,
    btc_index: int | None,
    client_id: str,
    oid: int | None,
) -> bool:
    if btc_index is None:
        return False
    if oid is None:
        action = cancel_by_cloid_action([{"asset_index": btc_index, "client_id": client_id}])
    else:
        action = cancel_action([{"asset_index": btc_index, "oid": oid}])
    nonce, signature = _sign_now(secret, action, nonces, signer, agent_address, output)
    raw = await exchange.post_action(action, nonce, signature)
    outcomes = parse_cancel_response(raw, 1)
    if isinstance(outcomes[0], Error):
        output("CANCEL_ERROR")
        return False
    output("CANCELLED")
    return True


def main() -> None:
    send = wants_send(sys.argv)
    asyncio.run(_run(send))


if __name__ == "__main__":
    main()
