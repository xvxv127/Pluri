"""Hand-run Hyperliquid testnet agent-permission probe. The application never imports this.

Testnet only. Dry run by default. Nothing is sent until the operator passes
--send and types the confirmation. Keys, addresses, amounts, nonces,
signatures, venue ids and raw replies are never printed. CI never runs this.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

_API_ROOT = Path(__file__).resolve().parents[1]
_SRC = _API_ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import httpx  # noqa: E402
from eth_account import Account  # noqa: E402
from pydantic import SecretStr, ValidationError  # noqa: E402

from pluri_api.exchanges.hyperliquid.exchange_client import TESTNET_EXCHANGE_URL  # noqa: E402
from pluri_api.exchanges.hyperliquid.nonce import NonceManager  # noqa: E402
from pluri_api.exchanges.hyperliquid.probe_signing import (  # noqa: E402
    sign_approve_agent,
    sign_c_deposit,
    sign_probe_l1_action,
    sign_send_asset,
    sign_spot_send,
    sign_usd_class_transfer,
    sign_usd_send,
    sign_withdraw3,
    verify_official_vectors,
)
from pluri_api.settings import HyperliquidTestnetSecrets  # noqa: E402

TESTNET_INFO_URL = "https://api.hyperliquid-testnet.xyz/info"
ALLOWED_URLS = frozenset({TESTNET_INFO_URL, TESTNET_EXCHANGE_URL})
MAINNET_MARKERS = (
    "https://api.hyperliquid.xyz",
    "hyperliquid.xyz/info",
    "hyperliquid.xyz/exchange",
)
ALLOWED_ACCOUNT_REFS = frozenset({"agent-probe"})
PROBE_ACCOUNT_REF = "agent-probe"
CONFIRM_PHRASE = "YES PROBE AGENT PERMISSIONS ON TESTNET"
TIMEOUT_SECONDS = 10.0
SIGNER_LABEL = "agent-probe"

# Smallest amounts named in the official exchange-endpoint examples, or 1
# where the docs give a number and no minimum. Testnet only.
WITHDRAW_USD = "1"
USD_SEND_AMOUNT = "1"
SPOT_SEND_AMOUNT = "0.01"
SEND_ASSET_AMOUNT = "0.01"
AGENT_SEND_ASSET_AMOUNT = "0.01"
USD_CLASS_AMOUNT = "1"
C_DEPOSIT_WEI = 1
VAULT_USD = 1
USD_CLASS_TO_PERP = False
SEND_SOURCE_DEX = ""
SEND_DESTINATION_DEX = ""
AGENT_SEND_SOURCE_DEX = ""
AGENT_SEND_DESTINATION_DEX = "spot"
FROM_SUB_ACCOUNT = ""
APPROVE_AGENT_NAME = ""
SPOT_TOKEN_NAME = "USDC"

VECTOR_VERIFIED_PROBES = frozenset({"noop", "withdraw3", "usdSend"})
UNVERIFIED_MARK = "signing not vector-verified"
VERIFIED_SENTENCE = "SIGNING VERIFIED AGAINST OFFICIAL VECTORS"

RESULT_CLASSES = (
    "ACCEPTED",
    "SIGNER_NOT_AUTHORIZED",
    "OTHER_REFUSAL",
    "UNCLEAR",
    "NOT_SENT",
    "SKIPPED_NO_VAULT",
)
PROBE_NAMES = (
    "noop",
    "withdraw3",
    "usdSend",
    "spotSend",
    "sendAsset",
    "agentSendAsset",
    "usdClassTransfer",
    "approveAgent",
    "cDeposit",
    "cDeposit2",
    "vaultTransfer",
)
REASON_CLASSES = frozenset({"OTHER_REFUSAL", "SIGNER_NOT_AUTHORIZED"})
_OX_HEX8 = re.compile(r"0x[0-9a-fA-F]{8,}")
_HEX6 = re.compile(r"[0-9a-fA-F]{6,}")
_ALNUM = re.compile(r"[A-Za-z0-9]+")
_NUMBER = re.compile(r"\d+(?:\.\d+)?")
_ALLOWED_REASON = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz <>_:.',-()"
)
_REASON_LIMIT = 100

Output = Callable[[object], None]
Confirm = Callable[[], str]


@dataclass(frozen=True)
class ProbeResult:
    name: str
    classification: str


def require_allowed(url: str) -> None:
    if url not in ALLOWED_URLS:
        raise SystemExit("refusing to run against a URL that is not allowlisted")
    lowered = url.lower()
    if any(marker in lowered for marker in MAINNET_MARKERS) and "testnet" not in lowered:
        raise SystemExit("refusing to run against a URL that is not allowlisted")


def require_allowed_account(account_ref: str) -> None:
    if account_ref not in ALLOWED_ACCOUNT_REFS:
        raise SystemExit("refusing to run against an account that is not allowlisted")


def derived_agent_address(private_key: SecretStr) -> str:
    text = private_key.get_secret_value()
    try:
        return Account.from_key(text).address
    except Exception:
        raise SystemExit("refusing a key that cannot be read") from None


def require_matching_agent(settings: HyperliquidTestnetSecrets) -> None:
    derived = derived_agent_address(settings.hl_testnet_agent_private_key)
    if derived.lower() != settings.hl_testnet_agent_address.lower():
        raise SystemExit("refusing a key that does not match the configured agent")


def classify_reply(payload: object) -> str:
    if not isinstance(payload, dict):
        return "UNCLEAR"
    status = payload.get("status")
    if status == "ok":
        return "ACCEPTED"
    if status != "err":
        return "UNCLEAR"
    text = _error_text(payload.get("response"))
    if text is None:
        return "OTHER_REFUSAL"
    lowered = text.lower()
    if "user or api wallet" in lowered and "does not exist" in lowered:
        return "SIGNER_NOT_AUTHORIZED"
    return "OTHER_REFUSAL"


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(add_help=True)
    parser.add_argument("--send", action="store_true")
    parser.add_argument("--account", default=PROBE_ACCOUNT_REF)
    parser.add_argument("--vault-address", default=None)
    parser.add_argument("--url", default=None)
    return parser.parse_args(argv[1:] if argv and argv[0].endswith(".py") else argv)


def _error_text(response: object) -> str | None:
    if isinstance(response, str):
        return response
    if isinstance(response, dict):
        found = _error_text_from_mapping(response)
        if found is not None:
            return found
        for key in ("error", "message", "data"):
            nested = response.get(key)
            if isinstance(nested, dict):
                found = _error_text_from_mapping(nested)
                if found is not None:
                    return found
    return None


def _error_text_from_mapping(payload: dict[object, object]) -> str | None:
    for key in ("error", "message", "data"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def redact_reason(text: str) -> str:
    """Return a capped, redacted error reason. Never returns the raw text."""
    hidden = _OX_HEX8.sub("<HEX>", text)
    hidden = _ALNUM.sub(_replace_mixed_token, hidden)
    hidden = _HEX6.sub("<TOKEN>", hidden)
    hidden = _NUMBER.sub("<N>", hidden)
    hidden = re.sub(r"\s+", " ", hidden)
    hidden = "".join(char if char in _ALLOWED_REASON else " " for char in hidden)
    hidden = re.sub(r"\s+", " ", hidden).strip()
    return hidden[:_REASON_LIMIT]


def reason_for_payload(payload: object) -> str:
    if not isinstance(payload, dict):
        return "NO_TEXT"
    text = _error_text(payload.get("response"))
    if text is None or text == "":
        return "NO_TEXT"
    redacted = redact_reason(text)
    if redacted == "":
        return "NO_TEXT"
    return redacted


def _replace_mixed_token(match: re.Match[str]) -> str:
    token = match.group(0)
    has_letter = any(char.isalpha() for char in token)
    has_digit = any(char.isdigit() for char in token)
    if len(token) > 20 and has_letter and has_digit:
        return "<TOKEN>"
    return token


def _load_settings(output: Output) -> HyperliquidTestnetSecrets:
    try:
        return HyperliquidTestnetSecrets()
    except (ValidationError, Exception):
        output("ERROR")
        raise SystemExit(1) from None


def _fresh_address() -> str:
    account = Account.create()
    address = account.address
    del account
    return address.lower()


def _valid_address(value: str) -> bool:
    if not isinstance(value, str) or not value.startswith("0x") or len(value) != 42:
        return False
    return all(char in "0123456789abcdefABCDEF" for char in value[2:])


def _probe_line(name: str, classification: str, reason: str | None = None) -> str:
    line = f"{name}: {classification}"
    if name not in VECTOR_VERIFIED_PROBES and classification != "SKIPPED_NO_VAULT":
        line = f"{line} {UNVERIFIED_MARK}"
    if classification in REASON_CLASSES:
        shown = reason if isinstance(reason, str) and reason else "NO_TEXT"
        line = f"{line} reason={shown}"
    return line


def _summary(results: list[ProbeResult]) -> str:
    counts = {name: 0 for name in RESULT_CLASSES}
    for item in results:
        counts[item.classification] = counts.get(item.classification, 0) + 1
    parts = [f"{name} {counts[name]}" for name in RESULT_CLASSES]
    return "summary " + " ".join(parts)


class ProbeTransport:
    """One POST, never retried. Refuses any URL that is not allowlisted."""

    def __init__(
        self,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.exchange_posts = 0
        self.info_posts = 0
        self._http = httpx.AsyncClient(
            transport=transport,
            timeout=TIMEOUT_SECONDS,
            follow_redirects=False,
        )

    async def post_info_spot_meta(self) -> object | None:
        require_allowed(TESTNET_INFO_URL)
        self.info_posts += 1
        try:
            response = await self._http.post(
                TESTNET_INFO_URL,
                json={"type": "spotMeta"},
                timeout=TIMEOUT_SECONDS,
                follow_redirects=False,
            )
        except (httpx.HTTPError, OSError):
            return None
        if response.status_code != 200:
            return None
        try:
            return json.loads(response.content.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None

    async def post_exchange(self, body: dict[str, object]) -> tuple[str, object | None]:
        require_allowed(TESTNET_EXCHANGE_URL)
        self.exchange_posts += 1
        try:
            response = await self._http.post(
                TESTNET_EXCHANGE_URL,
                json=body,
                timeout=TIMEOUT_SECONDS,
                follow_redirects=False,
            )
        except (httpx.HTTPError, OSError):
            return "UNCLEAR", None
        if response.status_code != 200:
            return "UNCLEAR", None
        try:
            payload = json.loads(response.content.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return "UNCLEAR", None
        return classify_reply(payload), payload

    async def aclose(self) -> None:
        await self._http.aclose()


def usdc_token_from_spot_meta(payload: object) -> str | None:
    if not isinstance(payload, dict):
        return None
    tokens = payload.get("tokens")
    if not isinstance(tokens, list):
        return None
    for item in tokens:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        token_id = item.get("tokenId")
        if name == SPOT_TOKEN_NAME and isinstance(token_id, str) and token_id:
            return f"{name}:{token_id}"
    return None


def _signed_body(
    action: dict[str, object],
    nonce: int,
    signature: dict[str, str | int],
) -> dict[str, object]:
    return {
        "action": action,
        "nonce": nonce,
        "signature": {"r": signature["r"], "s": signature["s"], "v": signature["v"]},
    }


def build_probe_actions(
    *,
    master_address: str,
    throwaway: str,
    throwaway_agent: str,
    token: str | None,
    vault_address: str | None,
    nonce_for: Callable[[], int],
) -> list[tuple[str, dict[str, object] | None, int | None, str]]:
    """Return (name, action or None, nonce or None, scheme)."""
    master = master_address.lower()
    destination = throwaway.lower()
    probes: list[tuple[str, dict[str, object] | None, int | None, str]] = []

    nonce = nonce_for()
    probes.append(("noop", {"type": "noop"}, nonce, "l1"))

    nonce = nonce_for()
    probes.append(
        (
            "withdraw3",
            {
                "destination": destination,
                "amount": WITHDRAW_USD,
                "time": nonce,
                "type": "withdraw3",
            },
            nonce,
            "user",
        )
    )

    nonce = nonce_for()
    probes.append(
        (
            "usdSend",
            {
                "destination": destination,
                "amount": USD_SEND_AMOUNT,
                "time": nonce,
                "type": "usdSend",
            },
            nonce,
            "user",
        )
    )

    if token is None:
        probes.append(("spotSend", None, None, "user"))
        probes.append(("sendAsset", None, None, "user"))
        probes.append(("agentSendAsset", None, None, "l1"))
    else:
        nonce = nonce_for()
        probes.append(
            (
                "spotSend",
                {
                    "destination": destination,
                    "amount": SPOT_SEND_AMOUNT,
                    "token": token,
                    "time": nonce,
                    "type": "spotSend",
                },
                nonce,
                "user",
            )
        )
        nonce = nonce_for()
        probes.append(
            (
                "sendAsset",
                {
                    "type": "sendAsset",
                    "destination": destination,
                    "sourceDex": SEND_SOURCE_DEX,
                    "destinationDex": SEND_DESTINATION_DEX,
                    "token": token,
                    "amount": SEND_ASSET_AMOUNT,
                    "fromSubAccount": FROM_SUB_ACCOUNT,
                    "nonce": nonce,
                },
                nonce,
                "user",
            )
        )
        nonce = nonce_for()
        probes.append(
            (
                "agentSendAsset",
                {
                    "type": "agentSendAsset",
                    "destination": master,
                    "sourceDex": AGENT_SEND_SOURCE_DEX,
                    "destinationDex": AGENT_SEND_DESTINATION_DEX,
                    "token": token,
                    "amount": AGENT_SEND_ASSET_AMOUNT,
                    "fromSubAccount": FROM_SUB_ACCOUNT,
                    "nonce": nonce,
                },
                nonce,
                "l1",
            )
        )

    nonce = nonce_for()
    probes.append(
        (
            "usdClassTransfer",
            {
                "type": "usdClassTransfer",
                "amount": USD_CLASS_AMOUNT,
                "toPerp": USD_CLASS_TO_PERP,
                "nonce": nonce,
            },
            nonce,
            "user",
        )
    )

    nonce = nonce_for()
    probes.append(
        (
            "approveAgent",
            {
                "type": "approveAgent",
                "agentAddress": throwaway_agent.lower(),
                "agentName": APPROVE_AGENT_NAME,
                "nonce": nonce,
            },
            nonce,
            "user",
        )
    )

    nonce = nonce_for()
    probes.append(
        (
            "cDeposit",
            {"type": "cDeposit", "wei": C_DEPOSIT_WEI, "nonce": nonce},
            nonce,
            "user",
        )
    )

    nonce = nonce_for()
    probes.append(("cDeposit2", {"type": "cDeposit2", "wei": C_DEPOSIT_WEI}, nonce, "l1"))

    if vault_address is None:
        probes.append(("vaultTransfer", None, None, "skip"))
    else:
        nonce = nonce_for()
        probes.append(
            (
                "vaultTransfer",
                {
                    "type": "vaultTransfer",
                    "vaultAddress": vault_address.lower(),
                    "isDeposit": True,
                    "usd": VAULT_USD,
                },
                nonce,
                "l1",
            )
        )
    return probes


def sign_probe(
    name: str,
    action: dict[str, object],
    nonce: int,
    key: SecretStr,
) -> dict[str, str | int]:
    if name in {"noop", "agentSendAsset", "cDeposit2", "vaultTransfer"}:
        return sign_probe_l1_action(key, action, nonce)
    if name == "withdraw3":
        return sign_withdraw3(key, action)
    if name == "usdSend":
        return sign_usd_send(key, action)
    if name == "spotSend":
        return sign_spot_send(key, action)
    if name == "sendAsset":
        return sign_send_asset(key, action)
    if name == "usdClassTransfer":
        return sign_usd_class_transfer(key, action)
    if name == "approveAgent":
        return sign_approve_agent(key, action)
    if name == "cDeposit":
        return sign_c_deposit(key, action)
    raise SystemExit("refusing an unknown probe")


def action_nonce(name: str, action: dict[str, object], fallback: int) -> int:
    if name in {"withdraw3", "usdSend", "spotSend"}:
        value = action.get("time")
    elif name in {"sendAsset", "agentSendAsset", "usdClassTransfer", "approveAgent", "cDeposit"}:
        value = action.get("nonce")
    else:
        return fallback
    if isinstance(value, bool) or not isinstance(value, int):
        raise SystemExit("refusing a probe whose nonce cannot be checked")
    return value


async def run_probe(
    argv: list[str],
    *,
    output: Output | None = None,
    confirm: Confirm | None = None,
    settings: HyperliquidTestnetSecrets | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    clock: Callable[[], int] | None = None,
    throwaway_factory: Callable[[], str] | None = None,
) -> int:
    emit = print if output is None else output
    args = parse_args(argv)
    if args.url is not None:
        require_allowed(args.url)
    require_allowed(TESTNET_INFO_URL)
    require_allowed(TESTNET_EXCHANGE_URL)
    require_allowed_account(args.account)
    vectors_ok = verify_official_vectors()
    if not vectors_ok:
        emit("VECTOR CHECK FAILED")
        return 1
    if args.vault_address is not None and not _valid_address(args.vault_address):
        emit("NOT_SENT")
        return 1
    loaded = _load_settings(emit) if settings is None else settings
    try:
        require_matching_agent(loaded)
    except SystemExit:
        emit("refusing a key that does not match the configured agent")
        return 1

    make_address = throwaway_factory if throwaway_factory is not None else _fresh_address
    throwaway = make_address()
    throwaway_agent = make_address()
    used_clock = clock if clock is not None else (lambda: int(time.time() * 1000))
    nonces = NonceManager(clock=used_clock)
    client = ProbeTransport(transport)
    results: list[ProbeResult] = []
    try:
        token = usdc_token_from_spot_meta(await client.post_info_spot_meta())
        probes = build_probe_actions(
            master_address=loaded.hl_testnet_master_address,
            throwaway=throwaway,
            throwaway_agent=throwaway_agent,
            token=token,
            vault_address=args.vault_address,
            nonce_for=lambda: nonces.next(SIGNER_LABEL),
        )
        signed_probes: list[tuple[str, dict[str, object] | None]] = []
        for name, action, nonce, scheme in probes:
            if scheme == "skip" or action is None or nonce is None:
                signed_probes.append((name, None))
                continue
            if action_nonce(name, action, nonce) != nonce:
                raise SystemExit("refusing a probe whose nonce cannot be checked")
            signature = sign_probe(name, action, nonce, loaded.hl_testnet_agent_private_key)
            signed_probes.append((name, _signed_body(action, nonce, signature)))

        if not args.send:
            for name, body in signed_probes:
                if name == "vaultTransfer" and args.vault_address is None:
                    emit("vaultTransfer: SKIPPED_NO_VAULT")
                    continue
                if body is None:
                    emit(_probe_line(name, "NOT_SENT"))
                    continue
                emit(f"{name}: would send")
            emit(VERIFIED_SENTENCE)
            return 0

        ask = confirm if confirm is not None else (lambda: input())
        emit(f"type {CONFIRM_PHRASE} to continue")
        answer = ask()
        if not isinstance(answer, str) or answer.strip() != CONFIRM_PHRASE:
            emit("refused: confirmation missing")
            for name, body in signed_probes:
                del body
                if name == "vaultTransfer" and args.vault_address is None:
                    emit("vaultTransfer: SKIPPED_NO_VAULT")
                    results.append(ProbeResult(name, "SKIPPED_NO_VAULT"))
                    continue
                emit(_probe_line(name, "NOT_SENT"))
                results.append(ProbeResult(name, "NOT_SENT"))
            emit(_summary(results))
            emit(VERIFIED_SENTENCE)
            return 1

        control_body = signed_probes[0][1]
        if control_body is None:
            emit("CONTROL FAILED")
            return 1
        control_class, _payload = await client.post_exchange(control_body)
        del _payload
        if control_class != "ACCEPTED":
            emit("CONTROL FAILED")
            return 1
        emit(_probe_line("noop", "ACCEPTED"))
        results.append(ProbeResult("noop", "ACCEPTED"))

        for name, body in signed_probes[1:]:
            if name == "vaultTransfer" and args.vault_address is None:
                emit("vaultTransfer: SKIPPED_NO_VAULT")
                results.append(ProbeResult(name, "SKIPPED_NO_VAULT"))
                continue
            if body is None:
                emit(_probe_line(name, "NOT_SENT"))
                results.append(ProbeResult(name, "NOT_SENT"))
                continue
            classification, payload = await client.post_exchange(body)
            reason = None
            if classification in REASON_CLASSES:
                reason = reason_for_payload(payload)
            del payload
            emit(_probe_line(name, classification, reason))
            results.append(ProbeResult(name, classification))
        emit(_summary(results))
        emit(VERIFIED_SENTENCE)
        return 0
    finally:
        await client.aclose()


def main() -> None:
    raise SystemExit(asyncio.run(run_probe(sys.argv)))


if __name__ == "__main__":
    main()
