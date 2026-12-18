"""Exchange-reply capture script. No network, no .env.local, and no fixture files."""

from __future__ import annotations

import gzip
import importlib.util
import json
import re
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from eth_account import Account
from pydantic import SecretStr

from pluri_api.domain.errors import ValidationFailed
from pluri_api.exchanges.hyperliquid.exchange_client import HyperliquidExchangeClient
from pluri_api.exchanges.hyperliquid.info_client import (
    HyperliquidInfoClient,
    HyperliquidNetwork,
    reset_shared_limiters,
)
from pluri_api.exchanges.hyperliquid.nonce import NonceManager
from pluri_api.exchanges.hyperliquid.signing import cancel_action, sign_l1_action
from pluri_api.settings import HyperliquidTestnetSecrets

_SCRIPT = (
    Path(__file__).resolve().parents[1] / "scripts" / "capture_hyperliquid_exchange_replies.py"
)
_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "hyperliquid"
_META = (_FIXTURES / "testnet" / "meta.json").read_text(encoding="utf-8")
_MIDS = (_FIXTURES / "testnet" / "all_mids.json").read_text(encoding="utf-8")
_OPEN = json.loads(
    (_FIXTURES / "testnet_account" / "orderStatus_open_oid.json").read_text(encoding="utf-8")
)
_MASTER = "0x" + ("ab" * 20)
_KEY = "0x" + ("cd" * 32)
_AGENT = Account.from_key(_KEY).address
_INFO = "https://api.hyperliquid-testnet.xyz/info"
_EXCHANGE = "https://api.hyperliquid-testnet.xyz/exchange"
_OX40 = re.compile(r"(?i)0x[0-9a-fA-F]{40,}")
_LONG_DIGITS = re.compile(r"\d{8,}")
_ALLOWED = frozenset(
    {
        "MATCH",
        "MISMATCH",
        "RESTING",
        "CANCELLED",
        "CANCEL_ERROR",
        "ERROR",
        "REJECTED",
        "UNKNOWN",
        "LOOKUP FAILED",
        "CANCEL FAILED",
        "CLOID_MISMATCH",
        "SIG_R_OK",
        "SIG_S_OK",
        "SIG_R_FAILED",
        "SIG_S_FAILED",
        "SIG_NOT_FOUND",
        "dry run, nothing sent",
        "OPEN",
        "PARTIALLY_FILLED",
        "FILLED",
        "CANCELLED",
        "REJECTED",
        "EXPIRED",
    }
)
_CLOCK_START = 1_700_000_000_000


def _script():
    spec = importlib.util.spec_from_file_location(
        "capture_hyperliquid_exchange_replies", _SCRIPT
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _settings() -> HyperliquidTestnetSecrets:
    return HyperliquidTestnetSecrets(
        _env_file=None,
        hl_testnet_master_address=_MASTER,
        hl_testnet_agent_address=_AGENT,
        hl_testnet_agent_private_key=_KEY,
    )


def _assert_safe_output(lines: list[object]) -> None:
    for item in lines:
        text = str(item)
        assert _OX40.search(text) is None
        assert _LONG_DIGITS.search(text) is None
        if text in _ALLOWED:
            continue
        if text.startswith("REASON: ") and len(text) <= 208:
            continue
        raise AssertionError(f"unexpected script output: {text}")


def _json_response(payload: object) -> httpx.Response:
    if isinstance(payload, str):
        return httpx.Response(200, content=payload.encode("utf-8"))
    return httpx.Response(200, json=payload)


def _order_ok(oid: int, cloid: str) -> dict[str, object]:
    return {
        "status": "ok",
        "response": {
            "type": "order",
            "data": {"statuses": [{"resting": {"oid": oid, "cloid": cloid}}]},
        },
    }


def _order_error(reason: str) -> dict[str, object]:
    return {
        "status": "ok",
        "response": {"type": "order", "data": {"statuses": [{"error": reason}]}},
    }


def _cancel_ok() -> dict[str, object]:
    return {"status": "ok", "response": {"type": "cancel", "data": {"statuses": ["success"]}}}


def _cancel_error() -> dict[str, object]:
    return {
        "status": "ok",
        "response": {
            "type": "cancel",
            "data": {
                "statuses": [
                    {"error": "Order was never placed, already canceled, or filled."}
                ]
            },
        },
    }


def _status_body(oid: int, cloid: str) -> dict[str, object]:
    payload = json.loads(json.dumps(_OPEN))
    payload["order"]["order"]["oid"] = oid
    payload["order"]["order"]["cloid"] = cloid
    return payload


class _Venue:
    def __init__(
        self,
        *,
        timeout_first_place: bool = False,
        crossing_rests: bool = False,
        reject_signature: bool = False,
        fail_first_cancel: bool = False,
    ) -> None:
        self.requests: list[tuple[str, dict[str, object]]] = []
        self.orders: dict[int, dict[str, object]] = {}
        self.by_cloid: dict[str, int] = {}
        self.next_oid = 67322170136
        self.place_count = 0
        self.cancel_count = 0
        self.timeout_first_place = timeout_first_place
        self.crossing_rests = crossing_rests
        self.reject_signature = reject_signature
        self.fail_first_cancel = fail_first_cancel

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        url = str(request.url)
        self.requests.append((url, body))
        if url == _INFO:
            return self._info(body)
        if url == _EXCHANGE:
            return self._exchange(request, body)
        raise AssertionError("unexpected URL")

    def _info(self, body: dict[str, object]) -> httpx.Response:
        kind = body.get("type")
        if kind == "meta":
            return _json_response(_META)
        if kind == "allMids":
            return _json_response(_MIDS)
        if kind == "orderStatus":
            oid = body.get("oid")
            if isinstance(oid, str) and oid.startswith("0x"):
                found = self.by_cloid.get(oid.lower())
                if found is None:
                    return _json_response({"status": "unknownOid"})
                return _json_response(_status_body(found, oid))
            return _json_response({"status": "unknownOid"})
        raise AssertionError("unexpected info request")

    def _exchange(self, request: httpx.Request, body: dict[str, object]) -> httpx.Response:
        action = body.get("action")
        if not isinstance(action, dict):
            raise AssertionError("exchange action missing")
        kind = action.get("type")
        if kind == "order":
            return self._place(request, action)
        if kind in {"cancel", "cancelByCloid"}:
            return self._cancel(action)
        raise AssertionError("unexpected exchange action")

    def _place(self, request: httpx.Request, action: dict[str, object]) -> httpx.Response:
        self.place_count += 1
        if self.timeout_first_place and self.place_count == 1:
            raise httpx.ReadTimeout("timed out", request=request)
        orders = action.get("orders")
        if not isinstance(orders, list) or not orders or not isinstance(orders[0], dict):
            raise AssertionError("order wire missing")
        cloid = orders[0].get("c")
        price = orders[0].get("p")
        size = orders[0].get("s")
        if not isinstance(cloid, str) or not isinstance(price, str) or not isinstance(size, str):
            raise AssertionError("order fields missing")
        notional = Decimal(price) * Decimal(size)
        if self.place_count == 2 or notional < Decimal("10"):
            return _json_response(_order_error("Order must have minimum value of $10."))
        if self.place_count == 3 and not self.crossing_rests:
            return _json_response(
                _order_error("Post only order would have immediately matched.")
            )
        oid = self.next_oid
        self.next_oid += 1
        self.orders[oid] = {"cloid": cloid, "canceled": False}
        self.by_cloid[cloid.lower()] = oid
        return _json_response(_order_ok(oid, cloid))

    def _cancel(self, action: dict[str, object]) -> httpx.Response:
        self.cancel_count += 1
        if self.reject_signature:
            return _json_response({"status": "err", "response": "User or signature rejected"})
        if self.fail_first_cancel and self.cancel_count == 1:
            return _json_response(_cancel_error())
        cancels = action.get("cancels")
        if not isinstance(cancels, list) or not cancels or not isinstance(cancels[0], dict):
            raise AssertionError("cancel wire missing")
        item = cancels[0]
        if action.get("type") == "cancel" and item.get("o") == 1:
            return _json_response(_cancel_error())
        if action.get("type") == "cancelByCloid":
            cloid = item.get("cloid")
            if isinstance(cloid, str):
                oid = self.by_cloid.get(cloid.lower())
                if oid is None or self.orders[oid]["canceled"]:
                    return _json_response(_cancel_error())
                self.orders[oid]["canceled"] = True
                return _json_response(_cancel_ok())
        oid = item.get("o")
        if isinstance(oid, int) and oid in self.orders and not self.orders[oid]["canceled"]:
            self.orders[oid]["canceled"] = True
            return _json_response(_cancel_ok())
        return _json_response(_cancel_error())

    def exchange_requests(self) -> list[dict[str, object]]:
        return [body for url, body in self.requests if url == _EXCHANGE]

    def exchange_actions(self) -> list[str]:
        names: list[str] = []
        for body in self.exchange_requests():
            action = body.get("action")
            if isinstance(action, dict) and isinstance(action.get("type"), str):
                names.append(action["type"])
        return names


def _clock() -> int:
    return _CLOCK_START


async def _invoke(
    module: object,
    venue: _Venue,
    tmp_path: Path,
    *,
    send: bool,
    search_cap: int = 400,
) -> tuple[list[object], int | None]:
    lines: list[object] = []
    reset_shared_limiters()
    code: int | None = None
    raw_root = tmp_path / "raw"
    fixture_dir = tmp_path / "fixtures"
    raw_root.mkdir()
    try:
        await module._run(
            send,
            settings=_settings(),
            output=lines.append,
            info_transport=httpx.MockTransport(venue.handler),
            exchange_transport=httpx.MockTransport(venue.handler),
            raw_root=raw_root,
            fixture_dir=fixture_dir,
            nonce_clock=_clock,
            search_cap=search_cap,
        )
    except SystemExit as caught:
        code = caught.code if isinstance(caught.code, int) else 1
    finally:
        reset_shared_limiters()
    _assert_safe_output(lines)
    return lines, code


def test_script_refuses_arguments_other_than_send() -> None:
    module = _script()
    assert module.wants_send(["capture_hyperliquid_exchange_replies.py"]) is False
    assert module.wants_send(["capture_hyperliquid_exchange_replies.py", "--send"]) is True
    with pytest.raises(SystemExit, match="only --send"):
        module.wants_send(["capture_hyperliquid_exchange_replies.py", "--live"])


@pytest.mark.asyncio
async def test_dry_run_sends_nothing_to_the_exchange(tmp_path: Path) -> None:
    module = _script()
    venue = _Venue()
    lines, code = await _invoke(module, venue, tmp_path, send=False)
    assert code is None
    assert venue.exchange_requests() == []
    assert "dry run, nothing sent" in [str(item) for item in lines]
    assert list((tmp_path / "fixtures").glob("*")) == []


@pytest.mark.asyncio
async def test_send_sequence_records_a_b_c_and_d(tmp_path: Path) -> None:
    module = _script()
    venue = _Venue()
    lines, code = await _invoke(module, venue, tmp_path, send=True)
    text = [str(item) for item in lines]
    assert code is None
    assert venue.exchange_actions() == [
        "order",
        "cancelByCloid",
        "cancelByCloid",
        "order",
        "order",
        "cancel",
        "cancel",
    ]
    status_oids = [
        body.get("oid")
        for url, body in venue.requests
        if url == _INFO and body.get("type") == "orderStatus"
    ]
    assert len(status_oids) == 1
    assert isinstance(status_oids[0], str) and status_oids[0].startswith("0x")
    assert "RESTING" in text
    assert "OPEN" in text
    assert "CANCELLED" in text
    assert "CANCEL_ERROR" in text
    assert "ERROR" in text
    assert "REJECTED" in text
    assert "SIG_R_OK" in text
    assert "SIG_S_OK" in text
    assert any(item.startswith("REASON: ") for item in text)
    fixture_dir = tmp_path / "fixtures"
    assert (fixture_dir / "manifest.json").is_file()
    assert (fixture_dir / "A_place.json").is_file()
    assert not (fixture_dir / "meta.json").exists()
    assert not (fixture_dir / "allMids.json").exists()
    manifest = json.loads((fixture_dir / "manifest.json").read_text(encoding="utf-8"))
    fixture_names = {entry["file"] for entry in manifest["captures"]}
    assert "meta.json" not in fixture_names
    assert "allMids.json" not in fixture_names
    raw_dirs = list((tmp_path / "raw").iterdir())
    assert len(raw_dirs) == 1
    assert (raw_dirs[0] / "A_place.json").is_file()
    assert (raw_dirs[0] / "meta.json").is_file()
    assert (raw_dirs[0] / "allMids.json").is_file()


def test_short_signature_search_finds_r_and_s() -> None:
    module = _script()
    found_r = found_s = False
    secret = SecretStr(_KEY)
    action = {"type": "cancel", "cancels": [{"a": 3, "o": 1}]}
    for nonce in range(_CLOCK_START, _CLOCK_START + 400):
        signature = sign_l1_action(secret, action, nonce, HyperliquidNetwork.TESTNET)
        if module.minimal_hex_digits(signature["r"]) < 64:
            found_r = True
        if module.minimal_hex_digits(signature["s"]) < 64:
            found_s = True
        if found_r and found_s:
            break
    assert found_r is True
    assert found_s is True


@pytest.mark.asyncio
async def test_search_cap_reports_not_found(tmp_path: Path) -> None:
    module = _script()
    venue = _Venue()
    lines, code = await _invoke(module, venue, tmp_path, send=True, search_cap=0)
    text = [str(item) for item in lines]
    assert code is None
    assert text.count("SIG_NOT_FOUND") == 2
    assert "cancel" not in venue.exchange_actions()
    assert "SIG_R_OK" not in text
    assert "SIG_S_OK" not in text


@pytest.mark.asyncio
async def test_cleanup_runs_after_a_place_timeout(tmp_path: Path) -> None:
    module = _script()
    venue = _Venue(timeout_first_place=True)
    lines, code = await _invoke(module, venue, tmp_path, send=True)
    text = [str(item) for item in lines]
    assert code == 1
    assert "UNKNOWN" in text
    assert venue.place_count == 1
    cleanup = [
        body
        for body in venue.exchange_requests()
        if isinstance(body.get("action"), dict) and body["action"].get("type") == "cancelByCloid"
    ]
    assert len(cleanup) == 1


@pytest.mark.asyncio
async def test_crossing_order_that_rests_is_left_for_cleanup(tmp_path: Path) -> None:
    module = _script()
    venue = _Venue(crossing_rests=True)
    lines, code = await _invoke(module, venue, tmp_path, send=True)
    assert code is None
    assert "RESTING" in [str(item) for item in lines]
    assert any(item["canceled"] for item in venue.orders.values())


def _gzip_json(payload: object) -> tuple[bytes, bytes]:
    raw = json.dumps(payload).encode("utf-8")
    return raw, gzip.compress(raw)


@pytest.mark.asyncio
async def test_exchange_recorder_stores_decoded_gzip_json() -> None:
    module = _script()
    reset_shared_limiters()
    payload = {
        "status": "ok",
        "response": {"type": "cancel", "data": {"statuses": ["success"]}},
    }
    raw, compressed = _gzip_json(payload)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=compressed,
            headers={"Content-Encoding": "gzip", "Content-Type": "application/json"},
            request=request,
        )

    recorder = module.RecordingTransport(httpx.MockTransport(handler))
    client = HyperliquidExchangeClient(HyperliquidNetwork.TESTNET, transport=recorder)
    secret = SecretStr(_KEY)
    action = cancel_action([{"asset_index": 3, "oid": 1}])
    signature = sign_l1_action(secret, action, 1_700_000_000_000, HyperliquidNetwork.TESTNET)
    try:
        parsed = await client.post_action(action, 1_700_000_000_000, signature)
    finally:
        await client.aclose()
        reset_shared_limiters()
    assert parsed == payload
    assert recorder.records[-1]["raw"] == raw
    assert recorder.records[-1]["raw"] != compressed


@pytest.mark.asyncio
async def test_info_recorder_stores_decoded_gzip_json() -> None:
    module = _script()
    reset_shared_limiters()
    payload = {"BTC": "46027.5"}
    raw, compressed = _gzip_json(payload)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=compressed,
            headers={"Content-Encoding": "gzip", "Content-Type": "application/json"},
            request=request,
        )

    recorder = module.RecordingTransport(httpx.MockTransport(handler))
    http = httpx.AsyncClient(transport=recorder, timeout=10.0, follow_redirects=False)
    info = HyperliquidInfoClient(HyperliquidNetwork.TESTNET, http)
    try:
        parsed = await info.post_info("allMids")
    finally:
        await http.aclose()
        reset_shared_limiters()
    assert parsed == payload
    assert recorder.records[-1]["raw"] == raw
    assert recorder.records[-1]["raw"] != compressed


@pytest.mark.asyncio
async def test_failed_first_cancel_leaves_one_cleanup_cancel(tmp_path: Path) -> None:
    module = _script()
    venue = _Venue(fail_first_cancel=True)
    lines, code = await _invoke(module, venue, tmp_path, send=True)
    assert code is None
    assert "CANCEL_ERROR" in [str(item) for item in lines]
    cleanup = []
    for body in venue.exchange_requests():
        action = body.get("action")
        if not isinstance(action, dict) or action.get("type") != "cancel":
            continue
        cancels = action.get("cancels")
        if isinstance(cancels, list) and cancels and isinstance(cancels[0], dict):
            if cancels[0].get("o") != 1:
                cleanup.append(action)
    assert len(cleanup) == 1


@pytest.mark.asyncio
async def test_validation_failed_before_send_records_nothing() -> None:
    module = _script()
    recorder = module.RecordingTransport(httpx.MockTransport(lambda request: httpx.Response(200)))
    recorder.records.append({"url": "previous", "request": {}, "status": 200, "raw": b"{}"})
    named: list[tuple[str, dict[str, object]]] = []

    class _Boom:
        async def post_action(self, action: object, nonce: int, signature: object) -> object:
            raise ValidationFailed("exchange action is invalid")

    with pytest.raises(ValidationFailed):
        await module._place(
            _Boom(),
            recorder,
            named,
            "A_place",
            SecretStr(_KEY),
            NonceManager(clock=_clock),
            _AGENT.lower(),
            _AGENT,
            lambda _value: None,
            sign_l1_action,
            cancel_action([{"asset_index": 3, "oid": 1}]),
        )
    assert named == []
    assert len(recorder.records) == 1
