"""Capture testnet exchange replies for signing and order-error checks.

The application never imports this. Testnet only. Dry run unless --send is
given. The key, addresses, raw responses, and order ids are never printed.
Raw replies stay in a new folder under apps/api/captures_raw. Sanitized copies
go to tests/fixtures/hyperliquid/exchange_replies.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import sys
import zlib
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import ROUND_UP, Decimal
from pathlib import Path
from typing import Any

_API_ROOT = Path(__file__).resolve().parents[1]
_SRC = _API_ROOT / "src"
_SCRIPTS = Path(__file__).resolve().parent
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import capture_hyperliquid_account as account_capture  # noqa: E402
import httpx  # noqa: E402
import place_and_cancel_testnet_order as live_check  # noqa: E402
from eth_account import Account  # noqa: E402
from eth_account.messages import encode_typed_data  # noqa: E402
from pydantic import SecretStr, ValidationError  # noqa: E402

from pluri_api.domain.errors import (  # noqa: E402
    ExchangeRejected,
    UnknownOutcome,
    ValidationFailed,
)
from pluri_api.exchanges.hyperliquid.account import (  # noqa: E402
    VenueOrderState,
    parse_order_status,
)
from pluri_api.exchanges.hyperliquid.exchange_client import (  # noqa: E402
    TESTNET_EXCHANGE_URL,
    HyperliquidExchangeClient,
)
from pluri_api.exchanges.hyperliquid.exchange_responses import (  # noqa: E402
    Error,
    Filled,
    Resting,
    Success,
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
from pluri_api.settings import HyperliquidTestnetSecrets  # noqa: E402

TESTNET_INFO_URL = "https://api.hyperliquid-testnet.xyz/info"
ALLOWED_URLS = frozenset({TESTNET_INFO_URL, TESTNET_EXCHANGE_URL})
RAW_ROOT = _API_ROOT / "captures_raw"
FIXTURE_DIR = _API_ROOT / "tests" / "fixtures" / "hyperliquid" / "exchange_replies"
_SMALL_NOTIONAL = Decimal("5")
_ABOVE_MID = Decimal("1.05")
_SEARCH_CAP = 400
_MISSING_OID = 1
_RAW_ONLY = frozenset({"meta", "allMids"})
Output = Callable[[object], None]
Signer = Callable[[SecretStr, object, int, HyperliquidNetwork], dict[str, str | int]]

_STATUS_WORD = {
    VenueOrderState.OPEN: "OPEN",
    VenueOrderState.PARTIALLY_FILLED: "PARTIALLY_FILLED",
    VenueOrderState.FILLED: "FILLED",
    VenueOrderState.CANCELED: "CANCELLED",
    VenueOrderState.REJECTED: "REJECTED",
    VenueOrderState.OTHER: "UNKNOWN",
    VenueOrderState.UNKNOWN_OID: "UNKNOWN",
}


def decode_recorded_body(raw: bytes, headers: httpx.Headers) -> bytes:
    """Return the body the client sees after content decoding."""
    encoding = headers.get("content-encoding", "").strip().lower()
    if encoding in {"", "identity"}:
        return raw
    if encoding == "gzip":
        try:
            return gzip.decompress(raw)
        except gzip.BadGzipFile:
            return raw
    if encoding == "deflate":
        try:
            return zlib.decompress(raw)
        except zlib.error:
            try:
                return zlib.decompress(raw, -zlib.MAX_WBITS)
            except zlib.error:
                return raw
    raise ValueError("content encoding is not supported")


async def read_transport_bytes(response: httpx.Response) -> bytes:
    """Read the transport body before client decoding when the stream is open."""
    if response.is_stream_consumed:
        return response.content
    chunks: list[bytes] = []
    async for chunk in response.aiter_raw():
        chunks.append(chunk)
    return b"".join(chunks)


def decoded_response(
    response: httpx.Response, raw: bytes, request: httpx.Request
) -> httpx.Response:
    """Hand the client a decoded body with no content-encoding header."""
    headers = httpx.Headers(response.headers)
    if "content-encoding" in headers:
        del headers["content-encoding"]
    headers["content-length"] = str(len(raw))
    return httpx.Response(
        response.status_code,
        headers=headers,
        content=raw,
        request=request,
    )


class RecordingTransport(httpx.AsyncBaseTransport):
    """Record each decoded reply. The inner transport does the I/O."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self._inner = inner
        self.records: list[dict[str, Any]] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        try:
            response = await self._inner.handle_async_request(request)
        except Exception:
            self.records.append(
                {
                    "url": str(request.url),
                    "request": _request_json(request),
                    "status": None,
                    "raw": None,
                }
            )
            raise
        compressed = await read_transport_bytes(response)
        raw = decode_recorded_body(compressed, response.headers)
        self.records.append(
            {
                "url": str(request.url),
                "request": _request_json(request),
                "status": response.status_code,
                "raw": raw,
            }
        )
        return decoded_response(response, raw, request)

    async def aclose(self) -> None:
        await self._inner.aclose()


def wants_send(argv: list[str]) -> bool:
    return live_check.wants_send(argv)


def choose_small_size(price: Decimal, sz_decimals: int) -> Decimal:
    """Size whose notional is about 5 dollars, rounded up to the lot size."""
    if not isinstance(price, Decimal) or not price.is_finite() or price <= 0:
        raise ValidationFailed("price is invalid")
    if isinstance(sz_decimals, bool) or not isinstance(sz_decimals, int) or sz_decimals < 0:
        raise ValidationFailed("sz_decimals is invalid")
    step = Decimal(1).scaleb(-sz_decimals)
    raw = _SMALL_NOTIONAL / price
    units = (raw / step).to_integral_value(rounding=ROUND_UP)
    size = units * step
    if size <= 0:
        size = step
    if not is_valid_size(size, sz_decimals):
        raise ValidationFailed("size is invalid")
    return size


def choose_crossing_buy_price(mid: Decimal, sz_decimals: int) -> Decimal:
    """About 5 percent above the mid, rounded up to a valid price."""
    if not isinstance(mid, Decimal) or not mid.is_finite() or mid <= 0:
        raise ValidationFailed("mid price is invalid")
    price = round_price(mid * _ABOVE_MID, sz_decimals, PriceDirection.UP)
    if not is_valid_price(price, sz_decimals):
        raise ValidationFailed("crossing buy price is invalid")
    return price


def minimal_hex_digits(value: object) -> int:
    """Count hex digits in the minimal form, ignoring a 0x prefix."""
    if not isinstance(value, str) or value == "":
        raise ValidationFailed("signature hex is invalid")
    text = value[2:] if value[:2].lower() == "0x" else value
    text = text.lstrip("0") or "0"
    return len(text)


def _request_json(request: httpx.Request) -> object:
    try:
        return json.loads(request.content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None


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


def _inner_transport(
    transport: httpx.AsyncBaseTransport | None,
) -> httpx.AsyncBaseTransport:
    if transport is not None:
        return transport
    return httpx.AsyncHTTPTransport()


def _http_client(transport: httpx.AsyncBaseTransport) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=transport, timeout=10.0, follow_redirects=False)


def _sign_now(
    secret: SecretStr,
    action: dict[str, object],
    nonces: NonceManager,
    signer: str,
    agent_address: str,
    output: Output,
    sign: Signer,
) -> tuple[int, dict[str, str | int]]:
    nonce = nonces.next(signer)
    signature = sign(secret, action, nonce, HyperliquidNetwork.TESTNET)
    if not _signature_matches(action, nonce, signature, agent_address):
        output("signature did not recover to the agent address")
        raise SystemExit(1)
    return nonce, signature


def _print_reason(output: Output, text: object) -> None:
    output("REASON: " + safe_exchange_text(text))


def _status_word(raw: object) -> str:
    parsed = parse_order_status(raw)
    return _STATUS_WORD.get(parsed.state, "UNKNOWN")


def _accepted_cancel(raw: object) -> bool | None:
    if isinstance(raw, dict) and raw.get("status") == "err":
        return False
    try:
        outcomes = parse_cancel_response(raw, 1)
    except UnknownOutcome:
        return None
    outcome = outcomes[0]
    if isinstance(outcome, Success):
        return True
    if isinstance(outcome, Error):
        text = outcome.message.lower()
        markers = (
            "never placed",
            "already canceled",
            "already cancelled",
            "or filled",
        )
        if any(marker in text for marker in markers):
            return True
        return False
    return None


def _top_level_rejected(exc: ExchangeRejected) -> bool:
    text = f"{exc.message} {exc.exchange_text}".lower()
    return any(word in text for word in ("user", "wallet", "signature"))


def search_short_signatures(
    secret: SecretStr,
    action: dict[str, object],
    nonces: NonceManager,
    signer: str,
    agent_address: str,
    output: Output,
    sign: Signer,
    *,
    cap: int = _SEARCH_CAP,
) -> tuple[tuple[int, dict[str, str | int]] | None, tuple[int, dict[str, str | int]] | None]:
    """Find one short-r signature and one short-s signature. Nothing is sent."""
    found_r: tuple[int, dict[str, str | int]] | None = None
    found_s: tuple[int, dict[str, str | int]] | None = None
    for _ in range(cap):
        nonce, signature = _sign_now(
            secret, action, nonces, signer, agent_address, output, sign
        )
        if found_r is None and minimal_hex_digits(signature["r"]) < 64:
            found_r = (nonce, signature)
        if found_s is None and minimal_hex_digits(signature["s"]) < 64:
            found_s = (nonce, signature)
        if found_r is not None and found_s is not None:
            break
    return found_r, found_s


def _new_raw_dir(root: Path) -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    path = root / f"exchange_replies_{stamp}"
    path.mkdir(parents=True, exist_ok=False)
    return path


def _attach_new_record(
    named: list[tuple[str, dict[str, Any]]],
    name: str,
    recorder: RecordingTransport,
    before: int,
) -> None:
    """Keep a reply only when this call added a new record."""
    if len(recorder.records) > before:
        named.append((name, recorder.records[-1]))


def _manifest_body(record: dict[str, Any]) -> dict[str, Any]:
    request = record.get("request")
    if not isinstance(request, dict):
        return {}
    if "action" in request and isinstance(request["action"], dict):
        return dict(request["action"])
    return dict(request)


async def _run(
    send: bool,
    *,
    settings: HyperliquidTestnetSecrets | None = None,
    output: Output | None = None,
    info_transport: httpx.AsyncBaseTransport | None = None,
    exchange_transport: httpx.AsyncBaseTransport | None = None,
    raw_root: Path | None = None,
    fixture_dir: Path | None = None,
    nonce_clock: Callable[[], int] | None = None,
    sign: Signer | None = None,
    search_cap: int = _SEARCH_CAP,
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

    info_recorder = RecordingTransport(_inner_transport(info_transport))
    exchange_recorder = RecordingTransport(_inner_transport(exchange_transport))
    http = _http_client(info_recorder)
    info = HyperliquidInfoClient(HyperliquidNetwork.TESTNET, http)
    exchange = HyperliquidExchangeClient(
        HyperliquidNetwork.TESTNET,
        transport=exchange_recorder,
    )
    placed: list[tuple[str, int | None]] = []
    btc: HyperliquidPerpetual | None = None
    nonces = NonceManager(clock=nonce_clock)
    secret = loaded.hl_testnet_agent_private_key
    signer_fn = sign_l1_action if sign is None else sign
    named: list[tuple[str, dict[str, Any]]] = []
    try:
        before_meta = len(info_recorder.records)
        universe = parse_universe(await info.post_info("meta"))
        _attach_new_record(named, "meta", info_recorder, before_meta)
        btc = _btc(universe)
        before_mids = len(info_recorder.records)
        mid = _mid(await info.post_info("allMids"))
        _attach_new_record(named, "allMids", info_recorder, before_mids)
        buy_price = live_check.choose_buy_price(mid, btc.sz_decimals)
        buy_size = live_check.choose_size(buy_price, btc.sz_decimals)
        signer = configured.lower()
        if not send:
            client_id = live_check.new_client_id()
            wire = order_wire(
                btc.asset_index, True, buy_price, buy_size, False, "Alo", client_id
            )
            _sign_now(
                secret,
                order_action([wire]),
                nonces,
                signer,
                configured,
                emit,
                signer_fn,
            )
            emit("dry run, nothing sent")
            return

        await _step_a(
            exchange,
            info,
            exchange_recorder,
            info_recorder,
            named,
            btc,
            loaded.hl_testnet_master_address,
            secret,
            nonces,
            signer,
            configured,
            emit,
            signer_fn,
            buy_price,
            buy_size,
            placed,
        )
        await _step_b(
            exchange,
            exchange_recorder,
            named,
            btc,
            secret,
            nonces,
            signer,
            configured,
            emit,
            signer_fn,
            buy_price,
            placed,
        )
        await _step_c(
            exchange,
            exchange_recorder,
            named,
            btc,
            secret,
            nonces,
            signer,
            configured,
            emit,
            signer_fn,
            mid,
            buy_size,
            placed,
        )
        await _step_d(
            exchange,
            exchange_recorder,
            named,
            btc,
            secret,
            nonces,
            signer,
            configured,
            emit,
            signer_fn,
            search_cap,
        )
    finally:
        if btc is not None:
            for client_id, oid in list(placed):
                try:
                    await _cleanup_cancel(
                        exchange,
                        secret,
                        nonces,
                        configured.lower(),
                        configured,
                        emit,
                        signer_fn,
                        btc.asset_index,
                        client_id,
                        oid,
                    )
                except (Exception, SystemExit):
                    emit("CANCEL FAILED")
        await exchange.aclose()
        await http.aclose()
        if send and named:
            _write_captures(
                named,
                loaded.hl_testnet_master_address,
                loaded.hl_testnet_agent_address,
                raw_root if raw_root is not None else RAW_ROOT,
                fixture_dir if fixture_dir is not None else FIXTURE_DIR,
            )


async def _place(
    exchange: HyperliquidExchangeClient,
    recorder: RecordingTransport,
    named: list[tuple[str, dict[str, Any]]],
    name: str,
    secret: SecretStr,
    nonces: NonceManager,
    signer: str,
    agent_address: str,
    output: Output,
    sign: Signer,
    action: dict[str, object],
) -> object:
    nonce, signature = _sign_now(
        secret, action, nonces, signer, agent_address, output, sign
    )
    before = len(recorder.records)
    try:
        raw = await exchange.post_action(action, nonce, signature)
    except Exception:
        _attach_new_record(named, name, recorder, before)
        raise
    _attach_new_record(named, name, recorder, before)
    return raw


async def _step_a(
    exchange: HyperliquidExchangeClient,
    info: HyperliquidInfoClient,
    exchange_recorder: RecordingTransport,
    info_recorder: RecordingTransport,
    named: list[tuple[str, dict[str, Any]]],
    btc: HyperliquidPerpetual,
    master: str,
    secret: SecretStr,
    nonces: NonceManager,
    signer: str,
    agent_address: str,
    output: Output,
    sign: Signer,
    price: Decimal,
    size: Decimal,
    placed: list[tuple[str, int | None]],
) -> None:
    client_id = live_check.new_client_id()
    wire = order_wire(btc.asset_index, True, price, size, False, "Alo", client_id)
    action = order_action([wire])
    oid: int | None = None
    try:
        raw = await _place(
            exchange,
            exchange_recorder,
            named,
            "A_place",
            secret,
            nonces,
            signer,
            agent_address,
            output,
            sign,
            action,
        )
        outcome = parse_order_response(raw, 1)[0]
        reply_cloid: str | None = None
        if isinstance(outcome, Resting):
            output("RESTING")
            oid = outcome.oid
            reply_cloid = outcome.cloid
        elif isinstance(outcome, Filled):
            oid = outcome.oid
            reply_cloid = outcome.cloid
            output("FILLED")
        elif isinstance(outcome, Error):
            output("ERROR")
            _print_reason(output, outcome.message)
            return
        else:
            raise UnknownOutcome("hyperliquid exchange outcome is unknown")
        placed.append((client_id, oid))
        if reply_cloid is not None and reply_cloid.lower() != client_id.lower():
            output("CLOID_MISMATCH")
            raise SystemExit(1)
        before_status = len(info_recorder.records)
        try:
            status_raw = await info.post_info("orderStatus", user=master, oid=client_id)
            _attach_new_record(named, "A_orderStatus_cloid", info_recorder, before_status)
            output(_status_word(status_raw))
        except Exception:
            _attach_new_record(named, "A_orderStatus_cloid", info_recorder, before_status)
            output("LOOKUP FAILED")
        cancelled = await _cancel_and_record(
            exchange,
            exchange_recorder,
            named,
            "A_cancel_cloid",
            secret,
            nonces,
            signer,
            agent_address,
            output,
            sign,
            btc.asset_index,
            client_id,
            None,
        )
        if cancelled:
            placed[:] = [item for item in placed if item[0] != client_id]
        await _cancel_and_record(
            exchange,
            exchange_recorder,
            named,
            "A_cancel_cloid_again",
            secret,
            nonces,
            signer,
            agent_address,
            output,
            sign,
            btc.asset_index,
            client_id,
            None,
        )
    except UnknownOutcome:
        if (client_id, oid) not in placed:
            placed.append((client_id, oid))
        output("UNKNOWN")
        before_status = len(info_recorder.records)
        try:
            status_raw = await info.post_info("orderStatus", user=master, oid=client_id)
            _attach_new_record(named, "A_orderStatus_cloid", info_recorder, before_status)
            output(_status_word(status_raw))
        except Exception:
            _attach_new_record(named, "A_orderStatus_cloid", info_recorder, before_status)
            output("LOOKUP FAILED")
        raise SystemExit(1) from None


async def _step_b(
    exchange: HyperliquidExchangeClient,
    recorder: RecordingTransport,
    named: list[tuple[str, dict[str, Any]]],
    btc: HyperliquidPerpetual,
    secret: SecretStr,
    nonces: NonceManager,
    signer: str,
    agent_address: str,
    output: Output,
    sign: Signer,
    price: Decimal,
    placed: list[tuple[str, int | None]],
) -> None:
    client_id = live_check.new_client_id()
    size = choose_small_size(price, btc.sz_decimals)
    wire = order_wire(btc.asset_index, True, price, size, False, "Alo", client_id)
    action = order_action([wire])
    try:
        raw = await _place(
            exchange,
            recorder,
            named,
            "B_place",
            secret,
            nonces,
            signer,
            agent_address,
            output,
            sign,
            action,
        )
        outcome = parse_order_response(raw, 1)[0]
        if isinstance(outcome, Error):
            output("ERROR")
            _print_reason(output, outcome.message)
            return
        if isinstance(outcome, Resting):
            output("RESTING")
            placed.append((client_id, outcome.oid))
            return
        if isinstance(outcome, Filled):
            placed.append((client_id, outcome.oid))
            output("FILLED")
            return
        raise UnknownOutcome("hyperliquid exchange outcome is unknown")
    except UnknownOutcome:
        placed.append((client_id, None))
        output("UNKNOWN")
        raise SystemExit(1) from None


async def _step_c(
    exchange: HyperliquidExchangeClient,
    recorder: RecordingTransport,
    named: list[tuple[str, dict[str, Any]]],
    btc: HyperliquidPerpetual,
    secret: SecretStr,
    nonces: NonceManager,
    signer: str,
    agent_address: str,
    output: Output,
    sign: Signer,
    mid: Decimal,
    size: Decimal,
    placed: list[tuple[str, int | None]],
) -> None:
    client_id = live_check.new_client_id()
    price = choose_crossing_buy_price(mid, btc.sz_decimals)
    wire = order_wire(btc.asset_index, True, price, size, False, "Alo", client_id)
    action = order_action([wire])
    try:
        raw = await _place(
            exchange,
            recorder,
            named,
            "C_place",
            secret,
            nonces,
            signer,
            agent_address,
            output,
            sign,
            action,
        )
        outcome = parse_order_response(raw, 1)[0]
        if isinstance(outcome, Error):
            output("REJECTED")
            _print_reason(output, outcome.message)
            return
        if isinstance(outcome, Resting):
            output("RESTING")
            placed.append((client_id, outcome.oid))
            return
        if isinstance(outcome, Filled):
            placed.append((client_id, outcome.oid))
            output("FILLED")
            return
        raise UnknownOutcome("hyperliquid exchange outcome is unknown")
    except UnknownOutcome:
        placed.append((client_id, None))
        output("UNKNOWN")
        raise SystemExit(1) from None


async def _step_d(
    exchange: HyperliquidExchangeClient,
    recorder: RecordingTransport,
    named: list[tuple[str, dict[str, Any]]],
    btc: HyperliquidPerpetual,
    secret: SecretStr,
    nonces: NonceManager,
    signer: str,
    agent_address: str,
    output: Output,
    sign: Signer,
    search_cap: int,
) -> None:
    action = cancel_action([{"asset_index": btc.asset_index, "oid": _MISSING_OID}])
    found_r, found_s = search_short_signatures(
        secret,
        action,
        nonces,
        signer,
        agent_address,
        output,
        sign,
        cap=search_cap,
    )
    if found_r is None:
        output("SIG_NOT_FOUND")
    else:
        await _send_found_cancel(
            exchange,
            recorder,
            named,
            "D_sig_r",
            action,
            found_r,
            output,
            "SIG_R_OK",
            "SIG_R_FAILED",
        )
    if found_s is None:
        output("SIG_NOT_FOUND")
    else:
        await _send_found_cancel(
            exchange,
            recorder,
            named,
            "D_sig_s",
            action,
            found_s,
            output,
            "SIG_S_OK",
            "SIG_S_FAILED",
        )


async def _send_found_cancel(
    exchange: HyperliquidExchangeClient,
    recorder: RecordingTransport,
    named: list[tuple[str, dict[str, Any]]],
    name: str,
    action: dict[str, object],
    found: tuple[int, dict[str, str | int]],
    output: Output,
    ok_word: str,
    failed_word: str,
) -> None:
    nonce, signature = found
    before = len(recorder.records)
    try:
        raw = await exchange.post_action(action, nonce, signature)
        _attach_new_record(named, name, recorder, before)
    except ExchangeRejected as exc:
        _attach_new_record(named, name, recorder, before)
        output(failed_word if _top_level_rejected(exc) else "UNKNOWN")
        return
    except UnknownOutcome:
        _attach_new_record(named, name, recorder, before)
        output("UNKNOWN")
        return
    accepted = _accepted_cancel(raw)
    if accepted is True:
        output(ok_word)
    elif accepted is False:
        output(failed_word)
    else:
        output("UNKNOWN")


async def _cancel_and_record(
    exchange: HyperliquidExchangeClient,
    recorder: RecordingTransport,
    named: list[tuple[str, dict[str, Any]]],
    name: str,
    secret: SecretStr,
    nonces: NonceManager,
    signer: str,
    agent_address: str,
    output: Output,
    sign: Signer,
    asset_index: int,
    client_id: str,
    oid: int | None,
) -> bool:
    if oid is None:
        action = cancel_by_cloid_action([{"asset_index": asset_index, "client_id": client_id}])
    else:
        action = cancel_action([{"asset_index": asset_index, "oid": oid}])
    nonce, signature = _sign_now(
        secret, action, nonces, signer, agent_address, output, sign
    )
    before = len(recorder.records)
    try:
        raw = await exchange.post_action(action, nonce, signature)
    except Exception:
        _attach_new_record(named, name, recorder, before)
        raise
    _attach_new_record(named, name, recorder, before)
    outcomes = parse_cancel_response(raw, 1)
    if isinstance(outcomes[0], Error):
        output("CANCEL_ERROR")
        return False
    output("CANCELLED")
    return True


async def _cleanup_cancel(
    exchange: HyperliquidExchangeClient,
    secret: SecretStr,
    nonces: NonceManager,
    signer: str,
    agent_address: str,
    output: Output,
    sign: Signer,
    asset_index: int,
    client_id: str,
    oid: int | None,
) -> None:
    if oid is None:
        action = cancel_by_cloid_action([{"asset_index": asset_index, "client_id": client_id}])
    else:
        action = cancel_action([{"asset_index": asset_index, "oid": oid}])
    nonce, signature = _sign_now(
        secret, action, nonces, signer, agent_address, output, sign
    )
    raw = await exchange.post_action(action, nonce, signature)
    outcomes = parse_cancel_response(raw, 1)
    if isinstance(outcomes[0], Error):
        output("CANCEL_ERROR")
    else:
        output("CANCELLED")


def _write_captures(
    named: list[tuple[str, dict[str, Any]]],
    master: str,
    agent: str,
    raw_root: Path,
    fixture_dir: Path,
) -> None:
    raw_dir = _new_raw_dir(raw_root)
    files: list[tuple[str, str]] = []
    entries: list[dict[str, Any]] = []
    captured_at = datetime.now(UTC).isoformat()
    agents = {agent}
    for name, record in named:
        payload, wrapped = account_capture.interpret_response(
            record.get("status"), record.get("raw")
        )
        account_capture._write_raw(
            raw_dir / f"{name}.json",
            record.get("raw"),
            payload,
            wrapped,
        )
        if name in _RAW_ONLY:
            continue
        sanitized_payload = account_capture.sanitize_account_payload(payload, master, agents)
        sanitized_body = account_capture.sanitize_account_payload(
            _manifest_body(record), master, agents
        )
        if not isinstance(sanitized_body, dict):
            raise SystemExit(1)
        text = json.dumps(sanitized_payload, indent=2) + "\n"
        files.append((name, text))
        entries.append(
            account_capture.manifest_entry(
                name,
                sanitized_body,
                record.get("status"),
                captured_at,
                payload,
                wrapped,
            )
        )
    manifest_text = json.dumps({"captures": entries}, indent=2) + "\n"
    try:
        account_capture.write_sanitized_capture(fixture_dir, files, manifest_text, master)
    except account_capture.SanitizedOutputRefused:
        raise SystemExit(1) from None


def main() -> None:
    send = wants_send(sys.argv)
    asyncio.run(_run(send))


if __name__ == "__main__":
    main()
