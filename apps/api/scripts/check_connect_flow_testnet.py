"""Hand-run Hyperliquid testnet connect-flow check. Dry run unless --run is given.

The application never imports this. Testnet only. Nothing is sent unless --run
is given. This script sends read-only info requests only. It never posts to the
exchange URL, never places orders, and never signs a trading action. Keys,
addresses, fingerprints and raw replies are never printed. CI never runs this.
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
import time
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

_API_ROOT = Path(__file__).resolve().parents[1]
_SRC = _API_ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import httpx  # noqa: E402
from eth_account import Account  # noqa: E402
from pydantic import ValidationError  # noqa: E402

from pluri_api.credentials.activation import (  # noqa: E402
    ActivationOutcome,
    PendingCredentialActivator,
)
from pluri_api.credentials.connect_service import (  # noqa: E402
    ConnectRejected,
    ConnectRequest,
    ConnectService,
)
from pluri_api.credentials.envelope import EnvelopeCipher, EnvelopeOpener  # noqa: E402
from pluri_api.credentials.fake_key_service import (  # noqa: E402
    FakeKeyService,
    KeyServiceRole,
)
from pluri_api.credentials.memory_store import InMemoryCredentialStore  # noqa: E402
from pluri_api.credentials.session_provider import HyperliquidRuntimeFactory  # noqa: E402
from pluri_api.exchanges.hyperliquid.exchange_client import (  # noqa: E402
    TESTNET_EXCHANGE_URL,
)
from pluri_api.exchanges.hyperliquid.info_client import (  # noqa: E402
    INFO_URLS,
    HyperliquidNetwork,
)
from pluri_api.settings import HyperliquidTestnetSecrets  # noqa: E402

TESTNET_INFO_URL = "https://api.hyperliquid-testnet.xyz/info"
ALLOWED_URLS = frozenset({TESTNET_INFO_URL})
MAINNET_MARKERS = (
    "https://api.hyperliquid.xyz",
    "hyperliquid.xyz/info",
    "hyperliquid.xyz/exchange",
)
_OX_HEX = re.compile(r"(?i)0x[0-9a-f]+")
_LONG_DIGITS = re.compile(r"\d{6,}")
_DAY_MS = 86_400_000
_USER_APPROVED = "connect-flow-user"
_USER_NOT_APPROVED = "connect-flow-other"
Output = Callable[[object], None]
SettingsLoader = Callable[[], HyperliquidTestnetSecrets]


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def redact_exchange_text(text: str) -> str:
    """Hide 0x-hex values and long digit runs before printing."""
    if not isinstance(text, str):
        return ""
    hidden = _OX_HEX.sub("<redacted>", text)
    return _LONG_DIGITS.sub("<redacted>", hidden)


def require_allowed(url: str) -> None:
    if url not in ALLOWED_URLS:
        raise SystemExit("refusing to run against a URL that is not allowlisted")
    lowered = url.lower()
    if any(marker in lowered for marker in MAINNET_MARKERS) and "testnet" not in lowered:
        raise SystemExit("refusing to run against a URL that is not allowlisted")


def require_testnet_network(network: HyperliquidNetwork) -> None:
    if network is not HyperliquidNetwork.TESTNET:
        raise SystemExit("refusing to run against a network that is not testnet")
    require_allowed(INFO_URLS[network])


def refuse_exchange_url(url: str) -> None:
    """This script never posts to the exchange URL."""
    if url == TESTNET_EXCHANGE_URL or url.rstrip("/") == TESTNET_EXCHANGE_URL:
        raise SystemExit("refusing to run against a URL that is not allowlisted")
    require_allowed(url)


class GuardedTransport(httpx.AsyncBaseTransport):
    """Refuse any URL that is not exactly the testnet info URL."""

    def __init__(
        self,
        inner: httpx.AsyncBaseTransport,
        *,
        allow_info: bool,
    ) -> None:
        self._inner = inner
        self._allow_info = allow_info

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        refuse_exchange_url(url)
        if not self._allow_info:
            raise SystemExit("refusing to run against a URL that is not allowlisted")
        require_allowed(url)
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(add_help=True)
    parser.add_argument("--run", action="store_true")
    return parser.parse_args(argv[1:])


def print_plan(output: Output) -> None:
    output("dry run, nothing sent")
    output("testnet only; mainnet is refused")
    output("nothing is sent unless --run is given")
    output("this script sends read-only info requests only")
    output("the exchange URL is refused")
    output("no orders and no trading signatures")


def _load_settings() -> HyperliquidTestnetSecrets:
    try:
        return HyperliquidTestnetSecrets()
    except (ValidationError, Exception):
        raise SystemExit(1) from None


def _emit(output: Output, line: str) -> None:
    output(redact_exchange_text(line))


def _fresh_key() -> str:
    account = Account.create()
    return "0x" + account.key.hex().removeprefix("0x")


def _connect_request(master: str, agent_key: str) -> ConnectRequest:
    return ConnectRequest.model_validate(
        {
            "exchange_code": "hyperliquid",
            "environment": "testnet",
            "master_address": master,
            "agent_private_key": agent_key,
        }
    )


def _invalidate_reason(store: InMemoryCredentialStore, credential_id: object) -> str:
    for row in reversed(store.audit_rows()):
        if row.credential_id == credential_id and row.action == "INVALIDATE":
            if isinstance(row.detail_code, str) and row.detail_code != "":
                return row.detail_code
    return "UNKNOWN"


def _days_left(valid_until_ms: int, now: int) -> int:
    remaining = valid_until_ms - now
    if remaining <= 0:
        return 0
    return remaining // _DAY_MS


def build_runtime_factory() -> HyperliquidRuntimeFactory:
    require_testnet_network(HyperliquidNetwork.TESTNET)
    info = GuardedTransport(httpx.AsyncHTTPTransport(), allow_info=True)
    exchange = GuardedTransport(httpx.AsyncHTTPTransport(), allow_info=False)
    return HyperliquidRuntimeFactory(
        info_transport=info,
        exchange_transport=exchange,
        clock_ms=now_ms,
    )


async def run_stages(
    settings: HyperliquidTestnetSecrets,
    output: Output,
    *,
    factory: HyperliquidRuntimeFactory | None = None,
) -> bool:
    store = InMemoryCredentialStore()
    keys = FakeKeyService()
    cipher = EnvelopeCipher(keys.handle(KeyServiceRole.API))
    opener = EnvelopeOpener(keys.handle(KeyServiceRole.WORKER))
    connect = ConnectService(store, cipher, now_ms, uuid4)
    runtime_factory = factory if factory is not None else build_runtime_factory()
    activator = PendingCredentialActivator(store, opener, runtime_factory, now_ms)
    master = settings.hl_testnet_master_address
    agent_key = settings.hl_testnet_agent_private_key.get_secret_value()
    expected = True

    # Stage D runs first. A second user cannot connect a master address that
    # the first user already holds as ACTIVE or PENDING. Stage D uses a
    # different user and a brand-new random key, then activation should
    # invalidate it. After that invalidate the venue slot is free for stage A.
    # A temporary D failure leaves the record PENDING, so this one-shot check
    # drops that in-memory record and still runs the later stages.
    throwaway = _fresh_key()
    try:
        pending_d = await connect.connect(
            _USER_NOT_APPROVED, _connect_request(master, throwaway)
        )
    except ConnectRejected as error:
        _emit(output, f"D not-approved: {error.reason}")
        expected = False
        pending_d = None
    else:
        outcome_d = await activator.activate_pending(pending_d.credential_id)
        if outcome_d is ActivationOutcome.INVALIDATED:
            reason = _invalidate_reason(store, pending_d.credential_id)
            _emit(output, f"D not-approved: INVALIDATED {reason}")
            if reason != "AGENT_NOT_APPROVED":
                expected = False
        else:
            _emit(output, f"D not-approved: {outcome_d.value}")
            expected = False
            if outcome_d is ActivationOutcome.RETRY_LATER:
                await store.invalidate(
                    pending_d.credential_id, "RETRY_LATER", now_ms()
                )

    try:
        pending_a = await connect.connect(
            _USER_APPROVED, _connect_request(master, agent_key)
        )
    except ConnectRejected as error:
        _emit(output, f"A connect: {error.reason}")
        _emit(output, "all stages as expected: no")
        return False
    fingerprint_ok = (
        isinstance(pending_a.fingerprint, str) and len(pending_a.fingerprint) == 8
    )
    _emit(output, f"A connect: {pending_a.status}")
    _emit(output, f"A fingerprint length 8: {'yes' if fingerprint_ok else 'no'}")
    if pending_a.status != "PENDING" or not fingerprint_ok:
        expected = False

    outcome_b = await activator.activate_pending(pending_a.credential_id)
    if outcome_b is ActivationOutcome.ACTIVATED:
        _emit(output, "B activate: ACTIVATED")
        meta = (await store.list_metadata(_USER_APPROVED))[0]
        until = meta.agent_valid_until_ms
        stored = "yes" if isinstance(until, int) else "no"
        days = _days_left(until, now_ms()) if isinstance(until, int) else 0
        _emit(output, f"agent days left: {days}")
        _emit(output, f"agent valid until set: {stored}")
        if stored != "yes":
            expected = False
    elif outcome_b is ActivationOutcome.INVALIDATED:
        reason = _invalidate_reason(store, pending_a.credential_id)
        _emit(output, f"B activate: INVALIDATED {reason}")
        expected = False
    else:
        _emit(output, f"B activate: {outcome_b.value}")
        expected = False

    try:
        await connect.connect(_USER_APPROVED, _connect_request(master, agent_key))
    except ConnectRejected as error:
        _emit(output, f"C duplicate: {error.reason}")
        if error.reason != "account_unavailable":
            expected = False
    else:
        _emit(output, "C duplicate: accepted")
        expected = False

    _emit(output, f"all stages as expected: {'yes' if expected else 'no'}")
    return expected


async def run_check(
    argv: list[str],
    *,
    output: Output | None = None,
    settings: HyperliquidTestnetSecrets | None = None,
    factory: HyperliquidRuntimeFactory | None = None,
) -> int:
    emit = print if output is None else output
    args = parse_args(argv)
    _emit(emit, "connect flow testnet check")
    if not args.run:
        print_plan(lambda line: _emit(emit, str(line)))
    try:
        loaded = _load_settings() if settings is None else settings
    except SystemExit:
        _emit(emit, "settings loaded: no")
        _emit(emit, "ERROR")
        return 1
    _emit(emit, "settings loaded: yes")
    if not args.run:
        _emit(emit, "network: not used (dry run)")
        return 0
    try:
        ok = await run_stages(loaded, emit, factory=factory)
    except SystemExit:
        raise
    except Exception as error:
        _emit(emit, type(error).__name__)
        _emit(emit, "all stages as expected: no")
        return 1
    return 0 if ok else 1


def main() -> None:
    raise SystemExit(asyncio.run(run_check(sys.argv)))


if __name__ == "__main__":
    main()
