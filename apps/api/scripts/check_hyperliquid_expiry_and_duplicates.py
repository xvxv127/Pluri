"""Check testnet expiry, duplicate client ids, and reuse after cancel.

The application never imports this. Testnet only. Dry run unless --send is
given. The key, addresses, raw responses, and order ids are never printed.
Raw replies stay in a new folder under apps/api/captures_raw. Sanitized copies
go to tests/fixtures/hyperliquid/expiry_replies.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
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
import capture_hyperliquid_exchange_replies as replies  # noqa: E402
import httpx  # noqa: E402
import place_and_cancel_testnet_order as live_check  # noqa: E402
from eth_account import Account  # noqa: E402
from eth_account.messages import encode_typed_data  # noqa: E402
from pydantic import SecretStr, ValidationError  # noqa: E402

from pluri_api.domain.errors import (  # noqa: E402
    ExchangeDown,
    ExchangeRejected,
    UnknownOutcome,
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
    parse_universe,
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
FIXTURE_DIR = _API_ROOT / "tests" / "fixtures" / "hyperliquid" / "expiry_replies"
_STALE_MS = 60_000
_FRESH_MS = 8_000
_RAW_ONLY = frozenset({"meta", "allMids"})
Output = Callable[[object], None]
Clock = Callable[[], int]

_STATUS_WORD = {
    VenueOrderState.OPEN: "OPEN",
    VenueOrderState.CANCELED: "CANCELLED",
    VenueOrderState.UNKNOWN_OID: "UNKNOWN",
}


def wants_send(argv: list[str]) -> bool:
    return live_check.wants_send(argv)


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _require_allowed(url: str) -> None:
    if url not in ALLOWED_URLS:
        raise SystemExit("refusing to run against a URL that is not allowlisted")


def _load_settings(output: Output) -> HyperliquidTestnetSecrets:
    try:
        return HyperliquidTestnetSecrets()
    except (ValidationError, Exception):
        output("ERROR")
        raise SystemExit(1) from None


def _derived_address(settings: HyperliquidTestnetSecrets, output: Output) -> str:
    try:
        secret = settings.hl_testnet_agent_private_key
        return Account.from_key(secret.get_secret_value()).address
    except Exception:
        output("ERROR")
        raise SystemExit(1) from None


def _btc(universe: list[HyperliquidPerpetual]) -> HyperliquidPerpetual:
    for item in universe:
        if item.instrument.venue_symbol == "BTC":
            return item
    raise SystemExit("BTC is not in the universe")


def _signature_matches(
    action: dict[str, object],
    nonce: int,
    signature: dict[str, str | int],
    agent_address: str,
    expires_after: int,
) -> bool:
    digest = action_hash(action, nonce, None, expires_after)
    typed = l1_typed_data(digest, HyperliquidNetwork.TESTNET)
    recovered = Account.recover_message(
        encode_typed_data(full_message=typed),
        vrs=(signature["v"], int(str(signature["r"]), 16), int(str(signature["s"]), 16)),
    )
    return recovered.lower() == agent_address.lower()


def _sign_now(
    secret: SecretStr,
    action: dict[str, object],
    nonces: NonceManager,
    signer: str,
    agent_address: str,
    output: Output,
    expires_after: int,
) -> tuple[int, dict[str, str | int]]:
    nonce = nonces.next(signer)
    signature = sign_l1_action(
        secret,
        action,
        nonce,
        HyperliquidNetwork.TESTNET,
        expires_after=expires_after,
    )
    if not _signature_matches(action, nonce, signature, agent_address, expires_after):
        output("ERROR")
        raise SystemExit(1)
    return nonce, signature


def _print_reason(output: Output, text: object) -> None:
    output("REASON: " + safe_exchange_text(text))


def _top_level_err(exc: ExchangeRejected) -> bool:
    """True when the exchange returned status 200 with a top-level err body."""
    return exc.exchange_text == "err"


def _fail(output: Output, word: str = "ERROR") -> None:
    output(word)
    raise SystemExit(1)


def _order_action(btc: HyperliquidPerpetual, client_id: str, price, size) -> dict[str, object]:
    wire = order_wire(btc.asset_index, True, price, size, False, "Alo", client_id)
    return order_action([wire])


def _fresh_expiry(clock: Clock) -> int:
    return clock() + _FRESH_MS


def _stale_expiry(clock: Clock) -> int:
    value = clock() - _STALE_MS
    if value < 0:
        raise SystemExit(1)
    return value


def _new_raw_dir(root: Path) -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    path = root / f"expiry_replies_{stamp}"
    path.mkdir(parents=True, exist_ok=False)
    return path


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
            replies._manifest_body(record), master, agents
        )
        if not isinstance(sanitized_body, dict):
            raise SystemExit(1)
        files.append((name, json.dumps(sanitized_payload, indent=2) + "\n"))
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


def _remember(placed: list[tuple[str, int | None]], client_id: str, oid: int | None) -> None:
    placed.append((client_id, oid))


def _set_own_oid(
    placed: list[tuple[str, int | None]],
    own_index: int,
    client_id: str,
    oid: int,
) -> None:
    if 0 <= own_index < len(placed) and placed[own_index][0] == client_id:
        placed[own_index] = (client_id, oid)


def _drop_own(
    placed: list[tuple[str, int | None]],
    own_index: int,
    client_id: str,
) -> None:
    if 0 <= own_index < len(placed) and placed[own_index][0] == client_id:
        del placed[own_index]


def _forget_oid(placed: list[tuple[str, int | None]], oid: int) -> None:
    placed[:] = [item for item in placed if item[1] != oid]


_STALE_REJECTED_STATES = frozenset(
    {
        VenueOrderState.UNKNOWN_OID,
        VenueOrderState.CANCELED,
        VenueOrderState.REJECTED,
    }
)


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
    now_ms: Clock | None = None,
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

    clock = _now_ms if now_ms is None else now_ms
    info_recorder = replies.RecordingTransport(replies._inner_transport(info_transport))
    exchange_recorder = replies.RecordingTransport(replies._inner_transport(exchange_transport))
    http = replies._http_client(info_recorder)
    info = HyperliquidInfoClient(HyperliquidNetwork.TESTNET, http)
    exchange = HyperliquidExchangeClient(
        HyperliquidNetwork.TESTNET,
        transport=exchange_recorder,
    )
    placed: list[tuple[str, int | None]] = []
    btc: HyperliquidPerpetual | None = None
    nonces = NonceManager(clock=nonce_clock)
    secret = loaded.hl_testnet_agent_private_key
    named: list[tuple[str, dict[str, Any]]] = []
    try:
        before_meta = len(info_recorder.records)
        universe = parse_universe(await info.post_info("meta"))
        replies._attach_new_record(named, "meta", info_recorder, before_meta)
        btc = _btc(universe)
        before_mids = len(info_recorder.records)
        mid = live_check._mid(await info.post_info("allMids"))
        replies._attach_new_record(named, "allMids", info_recorder, before_mids)
        price = live_check.choose_buy_price(mid, btc.sz_decimals)
        size = live_check.choose_size(price, btc.sz_decimals)
        signer = configured.lower()
        if not send:
            client_id = live_check.new_client_id()
            action = _order_action(btc, client_id, price, size)
            _sign_now(
                secret,
                action,
                nonces,
                signer,
                configured,
                emit,
                _fresh_expiry(clock),
            )
            emit("dry run, nothing sent")
            return

        try:
            fresh_id = await _step_stale(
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
                price,
                size,
                placed,
                clock,
            )
            if fresh_id is None:
                raise SystemExit(1)
            await _step_fresh_and_follow(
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
                price,
                size,
                placed,
                clock,
                fresh_id,
            )
        except SystemExit:
            raise
        except Exception:
            emit("ERROR")
            raise SystemExit(1) from None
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
                        btc.asset_index,
                        client_id,
                        oid,
                        _fresh_expiry(clock),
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


async def _post(
    exchange: HyperliquidExchangeClient,
    recorder: replies.RecordingTransport,
    named: list[tuple[str, dict[str, Any]]],
    name: str,
    secret: SecretStr,
    nonces: NonceManager,
    signer: str,
    agent_address: str,
    output: Output,
    action: dict[str, object],
    expires_after: int,
) -> object:
    nonce, signature = _sign_now(
        secret, action, nonces, signer, agent_address, output, expires_after
    )
    before = len(recorder.records)
    try:
        raw = await exchange.post_action(action, nonce, signature, expires_after=expires_after)
    except Exception:
        replies._attach_new_record(named, name, recorder, before)
        raise
    replies._attach_new_record(named, name, recorder, before)
    return raw


async def _lookup(
    info: HyperliquidInfoClient,
    recorder: replies.RecordingTransport,
    named: list[tuple[str, dict[str, Any]]],
    name: str,
    master: str,
    client_id: str,
    output: Output,
) -> VenueOrderState | None:
    before = len(recorder.records)
    try:
        raw = await info.post_info("orderStatus", user=master, oid=client_id)
        parsed = parse_order_status(raw)
    except Exception:
        replies._attach_new_record(named, name, recorder, before)
        output("LOOKUP FAILED")
        return None
    replies._attach_new_record(named, name, recorder, before)
    output(_STATUS_WORD.get(parsed.state, "UNKNOWN"))
    return parsed.state


async def _step_stale(
    exchange: HyperliquidExchangeClient,
    info: HyperliquidInfoClient,
    exchange_recorder: replies.RecordingTransport,
    info_recorder: replies.RecordingTransport,
    named: list[tuple[str, dict[str, Any]]],
    btc: HyperliquidPerpetual,
    master: str,
    secret: SecretStr,
    nonces: NonceManager,
    signer: str,
    agent_address: str,
    output: Output,
    price,
    size,
    placed: list[tuple[str, int | None]],
    clock: Clock,
) -> str | None:
    client_id = live_check.new_client_id()
    action = _order_action(btc, client_id, price, size)
    expires_after = _stale_expiry(clock)
    oid: int | None = None
    timed_out = False
    own_index = len(placed)
    _remember(placed, client_id, None)
    before_send = len(exchange_recorder.records)
    try:
        raw = await _post(
            exchange,
            exchange_recorder,
            named,
            "A_stale",
            secret,
            nonces,
            signer,
            agent_address,
            output,
            action,
            expires_after,
        )
        outcome = parse_order_response(raw, 1)[0]
        if isinstance(outcome, Resting):
            oid = outcome.oid
            _set_own_oid(placed, own_index, client_id, oid)
        elif isinstance(outcome, Filled):
            oid = outcome.oid
            _set_own_oid(placed, own_index, client_id, oid)
        elif isinstance(outcome, Error):
            _print_reason(output, outcome.message)
        elif isinstance(outcome, Waiting):
            output("UNKNOWN")
            raise SystemExit(1)
        else:
            output("UNKNOWN")
            raise SystemExit(1)
    except UnknownOutcome:
        timed_out = True
        output("UNKNOWN")
    except ExchangeRejected as exc:
        if not _top_level_err(exc):
            output("ERROR")
            raise SystemExit(1) from None
        _print_reason(output, exc.message)
    except ExchangeDown:
        _drop_own(placed, own_index, client_id)
        output("ERROR")
        raise SystemExit(1) from None
    except SystemExit:
        if len(exchange_recorder.records) == before_send:
            _drop_own(placed, own_index, client_id)
        raise
    except Exception:
        if len(exchange_recorder.records) == before_send:
            _drop_own(placed, own_index, client_id)
        output("ERROR")
        raise SystemExit(1) from None
    state = await _lookup(info, info_recorder, named, "A_orderStatus", master, client_id, output)
    if timed_out:
        raise SystemExit(1)
    if state is None:
        _fail(output)
    if oid is not None or state is VenueOrderState.OPEN:
        output("STALE_ACCEPTED")
        return live_check.new_client_id()
    if state in _STALE_REJECTED_STATES:
        output("STALE_REJECTED")
        _drop_own(placed, own_index, client_id)
        return live_check.new_client_id()
    _fail(output)


async def _step_fresh_and_follow(
    exchange: HyperliquidExchangeClient,
    info: HyperliquidInfoClient,
    exchange_recorder: replies.RecordingTransport,
    info_recorder: replies.RecordingTransport,
    named: list[tuple[str, dict[str, Any]]],
    btc: HyperliquidPerpetual,
    master: str,
    secret: SecretStr,
    nonces: NonceManager,
    signer: str,
    agent_address: str,
    output: Output,
    price,
    size,
    placed: list[tuple[str, int | None]],
    clock: Clock,
    client_id: str,
) -> None:
    fresh_oid = await _place_order(
        exchange,
        exchange_recorder,
        named,
        "B_fresh",
        btc,
        secret,
        nonces,
        signer,
        agent_address,
        output,
        client_id,
        price,
        size,
        placed,
        _fresh_expiry(clock),
        resting_word="RESTING",
        error_word="ERROR",
    )
    if fresh_oid is None:
        raise SystemExit(1)
    state = await _lookup(info, info_recorder, named, "B_orderStatus", master, client_id, output)
    if state is not VenueOrderState.OPEN:
        _fail(output)
    output("FRESH_OK")
    duplicate_oid = await _place_order(
        exchange,
        exchange_recorder,
        named,
        "C_duplicate",
        btc,
        secret,
        nonces,
        signer,
        agent_address,
        output,
        client_id,
        price,
        size,
        placed,
        _fresh_expiry(clock),
        resting_word="DUPLICATE_ACCEPTED",
        error_word="DUPLICATE_REJECTED",
    )
    if duplicate_oid is not None:
        # Two live orders share this client id, so a reuse result would mean nothing.
        return
    cancelled = await _cancel_by_client(
        exchange,
        exchange_recorder,
        named,
        "D_cancel",
        btc,
        secret,
        nonces,
        signer,
        agent_address,
        output,
        client_id,
        _fresh_expiry(clock),
    )
    if not cancelled:
        raise SystemExit(1)
    _forget_oid(placed, fresh_oid)
    await _place_order(
        exchange,
        exchange_recorder,
        named,
        "D_reuse",
        btc,
        secret,
        nonces,
        signer,
        agent_address,
        output,
        client_id,
        price,
        size,
        placed,
        _fresh_expiry(clock),
        resting_word="REUSE_ACCEPTED",
        error_word="REUSE_REJECTED",
    )


async def _place_order(
    exchange: HyperliquidExchangeClient,
    recorder: replies.RecordingTransport,
    named: list[tuple[str, dict[str, Any]]],
    name: str,
    btc: HyperliquidPerpetual,
    secret: SecretStr,
    nonces: NonceManager,
    signer: str,
    agent_address: str,
    output: Output,
    client_id: str,
    price,
    size,
    placed: list[tuple[str, int | None]],
    expires_after: int,
    *,
    resting_word: str,
    error_word: str,
) -> int | None:
    action = _order_action(btc, client_id, price, size)
    own_index = len(placed)
    _remember(placed, client_id, None)
    before_send = len(recorder.records)
    try:
        raw = await _post(
            exchange,
            recorder,
            named,
            name,
            secret,
            nonces,
            signer,
            agent_address,
            output,
            action,
            expires_after,
        )
        outcome = parse_order_response(raw, 1)[0]
    except UnknownOutcome:
        output("UNKNOWN")
        raise SystemExit(1) from None
    except ExchangeRejected as exc:
        if not _top_level_err(exc):
            output("ERROR")
            raise SystemExit(1) from None
        _drop_own(placed, own_index, client_id)
        output(error_word)
        _print_reason(output, exc.message)
        if error_word == "ERROR":
            raise SystemExit(1)
        return None
    except ExchangeDown:
        _drop_own(placed, own_index, client_id)
        output("ERROR")
        raise SystemExit(1) from None
    except SystemExit:
        if len(recorder.records) == before_send:
            _drop_own(placed, own_index, client_id)
        raise
    except Exception:
        if len(recorder.records) == before_send:
            _drop_own(placed, own_index, client_id)
            output("ERROR")
            raise SystemExit(1) from None
        output("UNKNOWN")
        raise SystemExit(1) from None
    if isinstance(outcome, Resting):
        _set_own_oid(placed, own_index, client_id, outcome.oid)
        output(resting_word)
        return outcome.oid
    if isinstance(outcome, Error):
        _drop_own(placed, own_index, client_id)
        output(error_word)
        _print_reason(output, outcome.message)
        if error_word == "ERROR":
            raise SystemExit(1)
        return None
    if isinstance(outcome, Filled):
        _set_own_oid(placed, own_index, client_id, outcome.oid)
        output("UNKNOWN")
        raise SystemExit(1)
    output("UNKNOWN")
    raise SystemExit(1)


async def _cancel_by_client(
    exchange: HyperliquidExchangeClient,
    recorder: replies.RecordingTransport,
    named: list[tuple[str, dict[str, Any]]],
    name: str,
    btc: HyperliquidPerpetual,
    secret: SecretStr,
    nonces: NonceManager,
    signer: str,
    agent_address: str,
    output: Output,
    client_id: str,
    expires_after: int,
) -> bool:
    action = cancel_by_cloid_action(
        [{"asset_index": btc.asset_index, "client_id": client_id}]
    )
    try:
        raw = await _post(
            exchange,
            recorder,
            named,
            name,
            secret,
            nonces,
            signer,
            agent_address,
            output,
            action,
            expires_after,
        )
    except UnknownOutcome:
        output("UNKNOWN")
        return False
    except ExchangeRejected:
        output("CANCEL_ERROR")
        return False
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
    asset_index: int,
    client_id: str,
    oid: int | None,
    expires_after: int,
) -> None:
    if oid is None:
        action = cancel_by_cloid_action(
            [{"asset_index": asset_index, "client_id": client_id}]
        )
    else:
        action = cancel_action([{"asset_index": asset_index, "oid": oid}])
    nonce, signature = _sign_now(
        secret, action, nonces, signer, agent_address, output, expires_after
    )
    raw = await exchange.post_action(action, nonce, signature, expires_after=expires_after)
    outcomes = parse_cancel_response(raw, 1)
    if isinstance(outcomes[0], Error):
        output("CANCEL_ERROR")
    else:
        output("CANCELLED")


def main() -> None:
    send = wants_send(sys.argv)
    asyncio.run(_run(send))


if __name__ == "__main__":
    main()
