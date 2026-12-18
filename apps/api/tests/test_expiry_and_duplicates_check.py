"""Expiry and duplicate check script. No network, no .env.local, and no fixture files."""

from __future__ import annotations

import gzip
import importlib.util
import json
import re
from pathlib import Path

import httpx
import pytest
from eth_account import Account
from pydantic import SecretStr

from pluri_api.exchanges.hyperliquid.exchange_client import HyperliquidExchangeClient
from pluri_api.exchanges.hyperliquid.info_client import (
    HyperliquidInfoClient,
    HyperliquidNetwork,
    reset_shared_limiters,
)
from pluri_api.exchanges.hyperliquid.signing import cancel_action, sign_l1_action
from pluri_api.settings import HyperliquidTestnetSecrets

_SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "scripts"
    / "check_hyperliquid_expiry_and_duplicates.py"
)
_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "hyperliquid"
_META = (_FIXTURES / "testnet" / "meta.json").read_text(encoding="utf-8")
_MIDS = (_FIXTURES / "testnet" / "all_mids.json").read_text(encoding="utf-8")
_OPEN = json.loads(
    (_FIXTURES / "testnet_account" / "orderStatus_open_oid.json").read_text(encoding="utf-8")
)
_FILLED = json.loads(
    (_FIXTURES / "testnet_account" / "orderStatus_filled_1.json").read_text(encoding="utf-8")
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
        "STALE_REJECTED",
        "STALE_ACCEPTED",
        "FRESH_OK",
        "DUPLICATE_REJECTED",
        "DUPLICATE_ACCEPTED",
        "REUSE_REJECTED",
        "REUSE_ACCEPTED",
        "RESTING",
        "OPEN",
        "CANCELLED",
        "CANCEL_ERROR",
        "ERROR",
        "UNKNOWN",
        "LOOKUP FAILED",
        "CANCEL FAILED",
        "dry run, nothing sent",
    }
)
_CLOCK_START = 1_700_000_000_000
_STALE_MS = 60_000
_FRESH_MS = 8_000


def _script():
    spec = importlib.util.spec_from_file_location(
        "check_hyperliquid_expiry_and_duplicates", _SCRIPT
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


def _filled_body(cloid: str) -> dict[str, object]:
    payload = json.loads(json.dumps(_FILLED))
    payload["order"]["order"]["coin"] = "BTC"
    payload["order"]["order"]["side"] = "B"
    payload["order"]["order"]["sz"] = "0.0"
    payload["order"]["order"]["cloid"] = cloid
    return payload


def _waiting_reply() -> dict[str, object]:
    return {
        "status": "ok",
        "response": {"type": "order", "data": {"statuses": ["waitingForFill"]}},
    }


def _order_filled(oid: int, cloid: str) -> dict[str, object]:
    return {
        "status": "ok",
        "response": {
            "type": "order",
            "data": {
                "statuses": [
                    {
                        "filled": {
                            "oid": oid,
                            "totalSz": "0.00038",
                            "avgPx": "31592",
                            "cloid": cloid,
                        }
                    }
                ]
            },
        },
    }


class _Venue:
    def __init__(
        self,
        *,
        stale_rests: bool = False,
        fresh_error: bool = False,
        duplicate_rests: bool = False,
        reuse_rests: bool = False,
        timeout_place: int | None = None,
        fail_d_cancel: bool = False,
        gzip_first_exchange: bool = False,
        stale_lookup: str | None = None,
        fresh_lookup: str | None = None,
        waiting_place: int | None = None,
        unreadable_place: int | None = None,
        connect_place: int | None = None,
        http_place: int | None = None,
        err_place: int | None = None,
        filled_place: int | None = None,
        timeout_cancel: bool = False,
    ) -> None:
        self.requests: list[tuple[str, dict[str, object]]] = []
        self.orders: dict[int, dict[str, object]] = {}
        self.by_cloid: dict[str, list[int]] = {}
        self.next_oid = 67322170136
        self.place_count = 0
        self.stale_rests = stale_rests
        self.fresh_error = fresh_error
        self.duplicate_rests = duplicate_rests
        self.reuse_rests = reuse_rests
        self.timeout_place = timeout_place
        self.fail_d_cancel = fail_d_cancel
        self.gzip_first_exchange = gzip_first_exchange
        self.stale_lookup = stale_lookup
        self.fresh_lookup = fresh_lookup
        self.waiting_place = waiting_place
        self.unreadable_place = unreadable_place
        self.connect_place = connect_place
        self.http_place = http_place
        self.err_place = err_place
        self.filled_place = filled_place
        self.timeout_cancel = timeout_cancel
        self.used_cloids: set[str] = set()
        self.status_count = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        url = str(request.url)
        self.requests.append((url, body))
        if url == _INFO:
            return self._info(body)
        if url == _EXCHANGE:
            response = self._exchange(request, body)
            if self.gzip_first_exchange and len(self.exchange_requests()) == 1:
                raw = response.content
                return httpx.Response(
                    200,
                    content=gzip.compress(raw),
                    headers={"Content-Encoding": "gzip", "Content-Type": "application/json"},
                    request=request,
                )
            return response
        raise AssertionError("unexpected URL")

    def _info(self, body: dict[str, object]) -> httpx.Response:
        kind = body.get("type")
        if kind == "meta":
            return _json_response(_META)
        if kind == "allMids":
            return _json_response(_MIDS)
        if kind == "orderStatus":
            self.status_count += 1
            oid = body.get("oid")
            if isinstance(oid, str) and oid.startswith("0x"):
                if self.status_count == 1 and self.stale_lookup == "filled":
                    return _json_response(_filled_body(oid))
                if self.status_count == 1 and self.stale_lookup == "unknownOid":
                    return _json_response({"status": "unknownOid"})
                if self.status_count == 2 and self.fresh_lookup == "unknownOid":
                    return _json_response({"status": "unknownOid"})
                found = self._live_oid(oid)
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
            return self._place(request, body, action)
        if kind in {"cancel", "cancelByCloid"}:
            return self._cancel(request, action)
        raise AssertionError("unexpected exchange action")

    def _place(
        self, request: httpx.Request, body: dict[str, object], action: dict[str, object]
    ) -> httpx.Response:
        self.place_count += 1
        if self.timeout_place == self.place_count:
            raise httpx.ReadTimeout("timed out", request=request)
        if self.connect_place == self.place_count:
            raise httpx.ConnectError("connect failed", request=request)
        if self.http_place == self.place_count:
            return httpx.Response(422, json={"error": "bad request"})
        if self.err_place == self.place_count:
            return _json_response({"status": "err", "response": "Action already expired."})
        if self.waiting_place == self.place_count:
            return _json_response(_waiting_reply())
        if self.unreadable_place == self.place_count:
            return _json_response({"status": "ok"})
        if self.filled_place == self.place_count:
            orders = action.get("orders")
            if not isinstance(orders, list) or not orders or not isinstance(orders[0], dict):
                raise AssertionError("order wire missing")
            cloid = orders[0].get("c")
            if not isinstance(cloid, str):
                raise AssertionError("client id missing")
            oid = self.next_oid
            self.next_oid += 1
            self.orders[oid] = {"cloid": cloid, "canceled": False}
            self.by_cloid.setdefault(cloid.lower(), []).append(oid)
            return _json_response(_order_filled(oid, cloid))
        orders = action.get("orders")
        if not isinstance(orders, list) or not orders or not isinstance(orders[0], dict):
            raise AssertionError("order wire missing")
        cloid = orders[0].get("c")
        if not isinstance(cloid, str):
            raise AssertionError("client id missing")
        expires = body.get("expiresAfter")
        if not isinstance(expires, int):
            raise AssertionError("expiresAfter missing")
        stale = expires <= _CLOCK_START
        if self.place_count == 1:
            if stale and not self.stale_rests:
                return _json_response(_order_error("Action already expired."))
            return self._rest(cloid)
        if self.place_count == 2:
            if self.fresh_error:
                return _json_response(_order_error("Order must have minimum value of $10."))
            return self._rest(cloid)
        if self.place_count == 3:
            if self.duplicate_rests:
                return self._rest(cloid)
            return _json_response(_order_error("Client order id already used."))
        if self.reuse_rests:
            return self._rest(cloid)
        return _json_response(_order_error("Client order id already used."))

    def _rest(self, cloid: str) -> httpx.Response:
        oid = self.next_oid
        self.next_oid += 1
        self.orders[oid] = {"cloid": cloid, "canceled": False}
        self.by_cloid.setdefault(cloid.lower(), []).append(oid)
        self.used_cloids.add(cloid.lower())
        return _json_response(_order_ok(oid, cloid))

    def _live_oid(self, cloid: str) -> int | None:
        for oid in reversed(self.by_cloid.get(cloid.lower(), [])):
            if not self.orders[oid]["canceled"]:
                return oid
        return None

    def _cancel(self, request: httpx.Request, action: dict[str, object]) -> httpx.Response:
        if self.timeout_cancel and action.get("type") == "cancelByCloid":
            raise httpx.ReadTimeout("timed out", request=request)
        if self.fail_d_cancel and action.get("type") == "cancelByCloid":
            self.fail_d_cancel = False
            return _json_response(_cancel_error())
        cancels = action.get("cancels")
        if not isinstance(cancels, list) or not cancels or not isinstance(cancels[0], dict):
            raise AssertionError("cancel wire missing")
        item = cancels[0]
        if action.get("type") == "cancelByCloid":
            cloid = item.get("cloid")
            if isinstance(cloid, str):
                oid = self._live_oid(cloid)
                if oid is None:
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

    def live_orders(self) -> list[int]:
        return [oid for oid, item in self.orders.items() if not item["canceled"]]


def _clock() -> int:
    return _CLOCK_START


async def _invoke(
    module: object,
    venue: _Venue,
    tmp_path: Path,
    *,
    send: bool,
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
            now_ms=_clock,
        )
    except SystemExit as caught:
        code = caught.code if isinstance(caught.code, int) else 1
    finally:
        reset_shared_limiters()
    _assert_safe_output(lines)
    return lines, code


def test_script_refuses_arguments_other_than_send() -> None:
    module = _script()
    assert module.wants_send(["check_hyperliquid_expiry_and_duplicates.py"]) is False
    assert module.wants_send(["check_hyperliquid_expiry_and_duplicates.py", "--send"]) is True
    with pytest.raises(SystemExit, match="only --send"):
        module.wants_send(["check_hyperliquid_expiry_and_duplicates.py", "--live"])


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
@pytest.mark.parametrize(
    ("stale_rests", "fresh_error", "duplicate_rests", "reuse_rests"),
    [
        (False, False, False, False),
        (True, False, False, False),
        (False, True, False, False),
        (True, True, False, False),
        (False, False, True, False),
        (False, False, False, True),
        (False, False, True, True),
        (True, False, True, False),
        (True, False, False, True),
        (True, False, True, True),
    ],
)
async def test_send_sequence_covers_each_outcome(
    tmp_path: Path,
    stale_rests: bool,
    fresh_error: bool,
    duplicate_rests: bool,
    reuse_rests: bool,
) -> None:
    module = _script()
    venue = _Venue(
        stale_rests=stale_rests,
        fresh_error=fresh_error,
        duplicate_rests=duplicate_rests,
        reuse_rests=reuse_rests,
    )
    lines, code = await _invoke(module, venue, tmp_path, send=True)
    text = [str(item) for item in lines]
    if fresh_error:
        assert code == 1
    else:
        assert code is None
    assert "MATCH" in text
    if stale_rests:
        assert "STALE_ACCEPTED" in text
        assert "OPEN" in text
    else:
        assert "STALE_REJECTED" in text
        assert "UNKNOWN" in text
    if fresh_error:
        assert "ERROR" in text
        assert "FRESH_OK" not in text
        assert any(item.startswith("REASON: ") for item in text)
    else:
        assert "RESTING" in text
        assert "FRESH_OK" in text
        if duplicate_rests:
            assert "DUPLICATE_ACCEPTED" in text
            assert "REUSE_ACCEPTED" not in text
            assert "REUSE_REJECTED" not in text
            requests = venue.exchange_requests()
            if stale_rests:
                assert len(requests) == 6
            else:
                assert len(requests) == 5
            assert all(
                not (
                    isinstance(body.get("action"), dict)
                    and body["action"].get("type") == "cancelByCloid"
                )
                for body in requests
            )
            cancel_oids = _cancel_oids(venue)
            assert len(cancel_oids) == len(set(cancel_oids))
            assert set(cancel_oids) == set(venue.orders)
        else:
            assert "DUPLICATE_REJECTED" in text
            assert "CANCELLED" in text
            if reuse_rests:
                assert "REUSE_ACCEPTED" in text
            else:
                assert "REUSE_REJECTED" in text
    for index, body in enumerate(venue.exchange_requests()):
        assert "expiresAfter" in body
        expires = body["expiresAfter"]
        assert isinstance(expires, int)
        if index == 0:
            assert expires == _CLOCK_START - _STALE_MS
        else:
            assert expires == _CLOCK_START + _FRESH_MS
    assert venue.live_orders() == []
    fixture_dir = tmp_path / "fixtures"
    assert (fixture_dir / "manifest.json").is_file()
    assert (fixture_dir / "A_stale.json").is_file()
    assert not (fixture_dir / "meta.json").exists()
    assert not (fixture_dir / "allMids.json").exists()
    raw_dirs = list((tmp_path / "raw").iterdir())
    assert len(raw_dirs) == 1
    assert (raw_dirs[0] / "A_stale.json").is_file()
    assert (raw_dirs[0] / "meta.json").is_file()


@pytest.mark.asyncio
async def test_cleanup_runs_after_a_place_timeout(tmp_path: Path) -> None:
    module = _script()
    venue = _Venue(timeout_place=1)
    lines, code = await _invoke(module, venue, tmp_path, send=True)
    text = [str(item) for item in lines]
    assert code == 1
    assert "UNKNOWN" in text
    cleanup = [
        body
        for body in venue.exchange_requests()
        if isinstance(body.get("action"), dict) and body["action"].get("type") == "cancelByCloid"
    ]
    assert len(cleanup) == 1
    assert cleanup[0]["expiresAfter"] == _CLOCK_START + _FRESH_MS


@pytest.mark.asyncio
async def test_cleanup_runs_after_a_fresh_place_timeout(tmp_path: Path) -> None:
    module = _script()
    venue = _Venue(timeout_place=2)
    lines, code = await _invoke(module, venue, tmp_path, send=True)
    text = [str(item) for item in lines]
    assert code == 1
    assert "UNKNOWN" in text
    assert venue.live_orders() == []
    cleanup = [
        body
        for body in venue.exchange_requests()
        if isinstance(body.get("action"), dict) and body["action"].get("type") == "cancelByCloid"
    ]
    assert len(cleanup) >= 1


@pytest.mark.asyncio
async def test_failed_step_d_cancel_leaves_cleanup(tmp_path: Path) -> None:
    module = _script()
    venue = _Venue(fail_d_cancel=True)
    lines, code = await _invoke(module, venue, tmp_path, send=True)
    text = [str(item) for item in lines]
    assert code == 1
    assert "CANCEL_ERROR" in text
    assert "REUSE_ACCEPTED" not in text
    assert "REUSE_REJECTED" not in text
    assert venue.place_count == 3
    assert venue.live_orders() == []
    assert any(
        isinstance(body.get("action"), dict) and body["action"].get("type") == "cancel"
        for body in _cleanup_cancels(venue)
    )


@pytest.mark.asyncio
async def test_gzip_exchange_reply_is_recorded_decoded(tmp_path: Path) -> None:
    module = _script()
    venue = _Venue(gzip_first_exchange=True)
    lines, code = await _invoke(module, venue, tmp_path, send=True)
    assert code is None
    assert "STALE_REJECTED" in [str(item) for item in lines]
    raw_dirs = list((tmp_path / "raw").iterdir())
    recorded = json.loads((raw_dirs[0] / "A_stale.json").read_text(encoding="utf-8"))
    assert recorded["response"]["data"]["statuses"][0]["error"] == "Action already expired."


@pytest.mark.asyncio
async def test_exchange_recorder_stores_decoded_gzip_json() -> None:
    module = _script()
    reset_shared_limiters()
    payload = {
        "status": "ok",
        "response": {"type": "cancel", "data": {"statuses": ["success"]}},
    }
    raw = json.dumps(payload).encode("utf-8")
    compressed = gzip.compress(raw)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=compressed,
            headers={"Content-Encoding": "gzip", "Content-Type": "application/json"},
            request=request,
        )

    recorder = module.replies.RecordingTransport(httpx.MockTransport(handler))
    client = HyperliquidExchangeClient(HyperliquidNetwork.TESTNET, transport=recorder)
    secret = SecretStr(_KEY)
    action = cancel_action([{"asset_index": 3, "oid": 1}])
    signature = sign_l1_action(
        secret,
        action,
        1_700_000_000_000,
        HyperliquidNetwork.TESTNET,
        expires_after=1_700_000_008_000,
    )
    try:
        parsed = await client.post_action(
            action, 1_700_000_000_000, signature, expires_after=1_700_000_008_000
        )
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
    raw = json.dumps(payload).encode("utf-8")
    compressed = gzip.compress(raw)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=compressed,
            headers={"Content-Encoding": "gzip", "Content-Type": "application/json"},
            request=request,
        )

    recorder = module.replies.RecordingTransport(httpx.MockTransport(handler))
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


def _cleanup_cancels(venue: _Venue) -> list[dict[str, object]]:
    found: list[dict[str, object]] = []
    for body in venue.exchange_requests():
        action = body.get("action")
        if isinstance(action, dict) and action.get("type") in {"cancel", "cancelByCloid"}:
            found.append(body)
    return found


@pytest.mark.asyncio
async def test_unreadable_reply_after_send_still_runs_cleanup(tmp_path: Path) -> None:
    module = _script()
    venue = _Venue(unreadable_place=2)
    lines, code = await _invoke(module, venue, tmp_path, send=True)
    text = [str(item) for item in lines]
    assert code == 1
    assert "UNKNOWN" in text
    assert "FRESH_OK" not in text
    assert any(
        isinstance(body.get("action"), dict) and body["action"].get("type") == "cancelByCloid"
        for body in _cleanup_cancels(venue)
    )


@pytest.mark.asyncio
async def test_duplicate_and_reuse_rejection_keep_step_b_for_cleanup(tmp_path: Path) -> None:
    module = _script()
    venue = _Venue(fail_d_cancel=True)
    lines, code = await _invoke(module, venue, tmp_path, send=True)
    text = [str(item) for item in lines]
    assert code == 1
    assert "DUPLICATE_REJECTED" in text
    assert "CANCEL_ERROR" in text
    assert "REUSE_ACCEPTED" not in text
    assert "REUSE_REJECTED" not in text
    assert venue.place_count == 3
    assert venue.live_orders() == []
    assert any(
        isinstance(body.get("action"), dict) and body["action"].get("type") == "cancel"
        for body in _cleanup_cancels(venue)
    )


@pytest.mark.asyncio
async def test_step_a_filled_lookup_prints_error_and_cleans_up(tmp_path: Path) -> None:
    module = _script()
    venue = _Venue(stale_lookup="filled")
    lines, code = await _invoke(module, venue, tmp_path, send=True)
    text = [str(item) for item in lines]
    assert code == 1
    assert "ERROR" in text
    assert "STALE_REJECTED" not in text
    assert "FRESH_OK" not in text
    assert any(
        isinstance(body.get("action"), dict) and body["action"].get("type") == "cancelByCloid"
        for body in _cleanup_cancels(venue)
    )


@pytest.mark.asyncio
async def test_step_a_unknown_oid_prints_stale_rejected(tmp_path: Path) -> None:
    module = _script()
    venue = _Venue(stale_lookup="unknownOid")
    lines, code = await _invoke(module, venue, tmp_path, send=True)
    text = [str(item) for item in lines]
    assert code is None
    assert "STALE_REJECTED" in text
    assert "UNKNOWN" in text


@pytest.mark.asyncio
async def test_step_b_unknown_lookup_prints_error_not_fresh_ok(tmp_path: Path) -> None:
    module = _script()
    venue = _Venue(fresh_lookup="unknownOid")
    lines, code = await _invoke(module, venue, tmp_path, send=True)
    text = [str(item) for item in lines]
    assert code == 1
    assert "RESTING" in text
    assert "UNKNOWN" in text
    assert "ERROR" in text
    assert "FRESH_OK" not in text
    assert venue.live_orders() == []


@pytest.mark.asyncio
async def test_waiting_for_fill_prints_unknown_and_cleans_up(tmp_path: Path) -> None:
    module = _script()
    venue = _Venue(waiting_place=2)
    lines, code = await _invoke(module, venue, tmp_path, send=True)
    text = [str(item) for item in lines]
    assert code == 1
    assert "UNKNOWN" in text
    assert "FRESH_OK" not in text
    assert any(
        isinstance(body.get("action"), dict) and body["action"].get("type") == "cancelByCloid"
        for body in _cleanup_cancels(venue)
    )


def _cancel_oids(venue: _Venue) -> list[int]:
    found: list[int] = []
    for body in venue.exchange_requests():
        action = body.get("action")
        if not isinstance(action, dict) or action.get("type") != "cancel":
            continue
        cancels = action.get("cancels")
        if isinstance(cancels, list) and cancels and isinstance(cancels[0], dict):
            oid = cancels[0].get("o")
            if isinstance(oid, int):
                found.append(oid)
    return found


@pytest.mark.asyncio
async def test_normal_run_sends_five_exchange_requests_and_no_cleanup(tmp_path: Path) -> None:
    module = _script()
    venue = _Venue()
    lines, code = await _invoke(module, venue, tmp_path, send=True)
    text = [str(item) for item in lines]
    assert code is None
    assert "STALE_REJECTED" in text
    assert "FRESH_OK" in text
    assert "DUPLICATE_REJECTED" in text
    assert "CANCELLED" in text
    assert "REUSE_REJECTED" in text
    requests = venue.exchange_requests()
    assert len(requests) == 5
    cancel_kinds = []
    for body in requests:
        action = body.get("action")
        if isinstance(action, dict) and action.get("type") in {"cancel", "cancelByCloid"}:
            cancel_kinds.append(action.get("type"))
    assert cancel_kinds == ["cancelByCloid"]


@pytest.mark.asyncio
async def test_duplicate_rest_cancels_each_order_id_once(tmp_path: Path) -> None:
    module = _script()
    venue = _Venue(duplicate_rests=True)
    lines, code = await _invoke(module, venue, tmp_path, send=True)
    assert code is None
    assert "DUPLICATE_ACCEPTED" in [str(item) for item in lines]
    assert "REUSE_ACCEPTED" not in [str(item) for item in lines]
    assert "REUSE_REJECTED" not in [str(item) for item in lines]
    assert len(venue.exchange_requests()) == 5
    assert all(
        not (
            isinstance(body.get("action"), dict)
            and body["action"].get("type") == "cancelByCloid"
        )
        for body in venue.exchange_requests()
    )
    oids = _cancel_oids(venue)
    assert oids
    assert len(oids) == len(set(oids))
    assert set(oids) == set(venue.orders)
    assert venue.live_orders() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout_place", [3, 4])
async def test_timeout_on_duplicate_or_reuse_cleans_up(
    tmp_path: Path, timeout_place: int
) -> None:
    module = _script()
    venue = _Venue(timeout_place=timeout_place)
    lines, code = await _invoke(module, venue, tmp_path, send=True)
    text = [str(item) for item in lines]
    assert code == 1
    assert "UNKNOWN" in text
    assert venue.live_orders() == []
    cloid_cancels = [
        body
        for body in venue.exchange_requests()
        if isinstance(body.get("action"), dict) and body["action"].get("type") == "cancelByCloid"
    ]
    if timeout_place == 3:
        assert any(
            isinstance(body.get("action"), dict) and body["action"].get("type") == "cancel"
            for body in _cleanup_cancels(venue)
        )
        assert len(cloid_cancels) >= 1
    else:
        assert len(cloid_cancels) >= 2


@pytest.mark.asyncio
async def test_connect_error_on_duplicate_prints_error_not_rejected(tmp_path: Path) -> None:
    module = _script()
    venue = _Venue(connect_place=3)
    lines, code = await _invoke(module, venue, tmp_path, send=True)
    text = [str(item) for item in lines]
    assert code == 1
    assert "ERROR" in text
    assert "DUPLICATE_REJECTED" not in text
    assert venue.live_orders() == []


@pytest.mark.asyncio
async def test_http_422_on_duplicate_prints_error_not_rejected(tmp_path: Path) -> None:
    module = _script()
    venue = _Venue(http_place=3)
    lines, code = await _invoke(module, venue, tmp_path, send=True)
    text = [str(item) for item in lines]
    assert code == 1
    assert "ERROR" in text
    assert "DUPLICATE_REJECTED" not in text
    assert venue.live_orders() == []
    assert any(
        isinstance(body.get("action"), dict) and body["action"].get("type") == "cancel"
        for body in _cleanup_cancels(venue)
    )


@pytest.mark.asyncio
async def test_top_level_err_on_duplicate_prints_rejected_and_reason(tmp_path: Path) -> None:
    module = _script()
    venue = _Venue(err_place=3)
    lines, code = await _invoke(module, venue, tmp_path, send=True)
    text = [str(item) for item in lines]
    assert code is None
    assert "DUPLICATE_REJECTED" in text
    assert any(item.startswith("REASON: ") for item in text)


@pytest.mark.asyncio
async def test_step_a_top_level_err_then_unknown_oid_is_stale_rejected(tmp_path: Path) -> None:
    module = _script()
    venue = _Venue(err_place=1)
    lines, code = await _invoke(module, venue, tmp_path, send=True)
    text = [str(item) for item in lines]
    assert code is None
    reason_at = next(index for index, item in enumerate(text) if item.startswith("REASON: "))
    unknown_at = text.index("UNKNOWN")
    rejected_at = text.index("STALE_REJECTED")
    assert reason_at < unknown_at < rejected_at


@pytest.mark.asyncio
async def test_step_a_http_422_prints_error_and_exits(tmp_path: Path) -> None:
    module = _script()
    venue = _Venue(http_place=1)
    lines, code = await _invoke(module, venue, tmp_path, send=True)
    text = [str(item) for item in lines]
    assert code == 1
    assert "ERROR" in text
    assert "STALE_REJECTED" not in text
    assert "FRESH_OK" not in text


@pytest.mark.asyncio
async def test_d_cancel_timeout_skips_reuse_and_cleans_up(tmp_path: Path) -> None:
    module = _script()
    venue = _Venue(timeout_cancel=True)
    lines, code = await _invoke(module, venue, tmp_path, send=True)
    text = [str(item) for item in lines]
    assert code == 1
    assert "UNKNOWN" in text
    assert "REUSE_ACCEPTED" not in text
    assert "REUSE_REJECTED" not in text
    assert venue.place_count == 3
    assert venue.live_orders() == []
    assert any(
        isinstance(body.get("action"), dict) and body["action"].get("type") == "cancel"
        for body in _cleanup_cancels(venue)
    )


@pytest.mark.asyncio
async def test_filled_duplicate_prints_unknown_and_cancels_that_order(tmp_path: Path) -> None:
    module = _script()
    venue = _Venue(filled_place=3)
    lines, code = await _invoke(module, venue, tmp_path, send=True)
    text = [str(item) for item in lines]
    assert code == 1
    assert "UNKNOWN" in text
    filled_oids = list(venue.orders)
    assert filled_oids
    assert any(oid in _cancel_oids(venue) for oid in filled_oids)
    assert venue.live_orders() == []


@pytest.mark.asyncio
async def test_connect_error_on_stale_place_sends_no_cancel(tmp_path: Path) -> None:
    module = _script()
    venue = _Venue(connect_place=1)
    lines, code = await _invoke(module, venue, tmp_path, send=True)
    text = [str(item) for item in lines]
    assert code == 1
    assert "ERROR" in text
    assert _cleanup_cancels(venue) == []
