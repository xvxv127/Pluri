"""Live-order script helpers and end-to-end dry runs. No network, no .env.local."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from eth_account import Account

from pluri_api.exchanges.hyperliquid.info_client import reset_shared_limiters
from pluri_api.exchanges.hyperliquid.instruments import is_valid_price, is_valid_size
from pluri_api.settings import HyperliquidTestnetSecrets

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "place_and_cancel_testnet_order.py"
_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "hyperliquid"
_META = (_FIXTURES / "testnet" / "meta.json").read_text(encoding="utf-8")
_MIDS = (_FIXTURES / "testnet" / "all_mids.json").read_text(encoding="utf-8")
_ABSTRACTION = (_FIXTURES / "testnet_account" / "userAbstraction.json").read_text(encoding="utf-8")
_OPEN = json.loads(
    (_FIXTURES / "testnet_account" / "orderStatus_open_oid.json").read_text(encoding="utf-8")
)
_CANCELED = json.loads(
    (_FIXTURES / "testnet_account" / "orderStatus_canceled_oid.json").read_text(encoding="utf-8")
)
_UNKNOWN = (_FIXTURES / "testnet_account" / "orderStatus_unknown_oid.json").read_text(
    encoding="utf-8"
)
_MASTER = "0x" + ("ab" * 20)
_KEY = "0x" + ("cd" * 32)
_AGENT = Account.from_key(_KEY).address
_INFO = "https://api.hyperliquid-testnet.xyz/info"
_EXCHANGE = "https://api.hyperliquid-testnet.xyz/exchange"
_READ_TYPES = frozenset({"meta", "allMids", "userAbstraction", "orderStatus"})
_OX40 = re.compile(r"(?i)0x[0-9a-fA-F]{40,}")
_LONG_DIGITS = re.compile(r"\d{8,}")
_DECIMAL = re.compile(r"^-?\d+(?:\.\d+)?$")
_ALLOWED = frozenset(
    {
        "MATCH",
        "MISMATCH",
        "BTC",
        "buy",
        "Alo",
        "2",
        "RESTING",
        "FILLED",
        "WAITING",
        "ERROR",
        "UNKNOWN",
        "CANCELLED",
        "CANCEL_ERROR",
        "CANCEL FAILED",
        "LOOKUP FAILED",
        "CLOID_MISMATCH",
        "dry run, nothing sent",
        "OPEN",
        "PARTIALLY_FILLED",
        "FILLED",
        "CANCELLED",
        "REJECTED",
        "EXPIRED",
        "CANCELED",
        "OTHER",
        "UNKNOWN_OID",
        "open",
        "canceled",
        "filled",
        "rejected",
        "triggered",
        "marginCanceled",
    }
)


def _script():
    spec = importlib.util.spec_from_file_location("place_and_cancel_testnet_order", _SCRIPT)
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
        if text in _ALLOWED or _DECIMAL.fullmatch(text):
            continue
        raise AssertionError(f"unexpected script output: {text}")


def _json_response(payload: object) -> httpx.Response:
    if isinstance(payload, str):
        return httpx.Response(200, content=payload.encode("utf-8"))
    return httpx.Response(200, json=payload)


def _status_body(oid: int, *, canceled: bool) -> dict[str, object]:
    payload = json.loads(json.dumps(_CANCELED if canceled else _OPEN))
    payload["order"]["order"]["oid"] = oid
    return payload


def _order_ok(oid: int, cloid: str | None) -> dict[str, object]:
    resting: dict[str, object] = {"oid": oid}
    if cloid is not None:
        resting["cloid"] = cloid
    return {
        "status": "ok",
        "response": {"type": "order", "data": {"statuses": [{"resting": resting}]}},
    }


def _order_error() -> dict[str, object]:
    return {
        "status": "ok",
        "response": {
            "type": "order",
            "data": {"statuses": [{"error": "Order must have minimum value of $10."}]},
        },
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


class _Venue:
    """Recorded-shape testnet replies. No network."""

    def __init__(
        self,
        *,
        place_error_first: bool = False,
        timeout_first_place: bool = False,
        fail_first_cancel: bool = False,
        fail_status_lookup: bool = False,
        fail_main_cancels: bool = False,
        cleanup_first_raises: bool = False,
        mismatch_cloid: bool = False,
        omit_second_cloid: bool = False,
        uppercase_first_cloid: bool = False,
    ) -> None:
        self.requests: list[tuple[str, dict[str, object]]] = []
        self.orders: dict[int, dict[str, object]] = {}
        self.by_cloid: dict[str, int] = {}
        self.next_oid = 67322170136
        self.place_count = 0
        self.cancel_count = 0
        self.place_error_first = place_error_first
        self.timeout_first_place = timeout_first_place
        self.fail_first_cancel = fail_first_cancel
        self.fail_status_lookup = fail_status_lookup
        self.fail_main_cancels = fail_main_cancels
        self.cleanup_first_raises = cleanup_first_raises
        self.mismatch_cloid = mismatch_cloid
        self.omit_second_cloid = omit_second_cloid
        self.uppercase_first_cloid = uppercase_first_cloid
        self.info_closed = False
        self.exchange_closed = False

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
        if kind == "userAbstraction":
            return _json_response(_ABSTRACTION)
        if kind == "orderStatus":
            if self.fail_status_lookup:
                return httpx.Response(400, json={"error": "lookup failed"})
            return self._order_status(body.get("oid"))
        raise AssertionError("unexpected info request")

    def _order_status(self, oid: object) -> httpx.Response:
        if isinstance(oid, str) and oid.startswith("0x"):
            found = self.by_cloid.get(oid.lower())
            if found is None:
                return _json_response(_UNKNOWN)
            oid = found
        if not isinstance(oid, int) or oid not in self.orders:
            return _json_response(_UNKNOWN)
        canceled = bool(self.orders[oid]["canceled"])
        return _json_response(_status_body(oid, canceled=canceled))

    def _exchange(self, request: httpx.Request, body: dict[str, object]) -> httpx.Response:
        action = body.get("action")
        if not isinstance(action, dict):
            raise AssertionError("exchange action missing")
        kind = action.get("type")
        if kind == "order":
            return self._place(request, action)
        if kind == "cancel":
            return self._cancel_oid(action)
        if kind == "cancelByCloid":
            return self._cancel_cloid(action)
        raise AssertionError("unexpected exchange action")

    def _place(self, request: httpx.Request, action: dict[str, object]) -> httpx.Response:
        self.place_count += 1
        if self.timeout_first_place and self.place_count == 1:
            raise httpx.ReadTimeout("timed out", request=request)
        if self.place_error_first and self.place_count == 1:
            return _json_response(_order_error())
        orders = action.get("orders")
        if not isinstance(orders, list) or not orders or not isinstance(orders[0], dict):
            raise AssertionError("order wire missing")
        cloid = orders[0].get("c")
        if not isinstance(cloid, str):
            raise AssertionError("client id missing")
        oid = self.next_oid
        self.next_oid += 1
        self.orders[oid] = {"cloid": cloid, "canceled": False}
        self.by_cloid[cloid.lower()] = oid
        reply_cloid: str | None = cloid
        if self.mismatch_cloid and self.place_count == 1:
            reply_cloid = "0x" + ("11" * 16)
        elif self.uppercase_first_cloid and self.place_count == 1:
            reply_cloid = cloid.upper()
        elif self.omit_second_cloid and self.place_count == 2:
            reply_cloid = None
        return _json_response(_order_ok(oid, reply_cloid))

    def _cancel_oid(self, action: dict[str, object]) -> httpx.Response:
        self.cancel_count += 1
        if self.fail_first_cancel and self.cancel_count == 1:
            return _json_response(_cancel_error())
        if self.fail_main_cancels and self.cancel_count <= 2:
            return _json_response(_cancel_error())
        if self.cleanup_first_raises and self.cancel_count == 3:
            raise SystemExit("signing failed")
        cancels = action.get("cancels")
        if not isinstance(cancels, list) or not cancels or not isinstance(cancels[0], dict):
            raise AssertionError("cancel wire missing")
        oid = cancels[0].get("o")
        if isinstance(oid, int) and oid in self.orders:
            self.orders[oid]["canceled"] = True
        return _json_response(_cancel_ok())

    def _cancel_cloid(self, action: dict[str, object]) -> httpx.Response:
        self.cancel_count += 1
        if self.fail_main_cancels and self.cancel_count <= 2:
            return _json_response(_cancel_error())
        cancels = action.get("cancels")
        if not isinstance(cancels, list) or not cancels or not isinstance(cancels[0], dict):
            raise AssertionError("cancel wire missing")
        cloid = cancels[0].get("cloid")
        if isinstance(cloid, str):
            oid = self.by_cloid.get(cloid.lower())
            if oid is not None:
                self.orders[oid]["canceled"] = True
        return _json_response(_cancel_ok())

    def exchange_requests(self) -> list[dict[str, object]]:
        return [body for url, body in self.requests if url == _EXCHANGE]

    def info_types(self) -> list[object]:
        return [body.get("type") for url, body in self.requests if url == _INFO]

    def trading_steps(self) -> list[str]:
        steps: list[str] = []
        for url, body in self.requests:
            if url == _EXCHANGE:
                action = body.get("action")
                if not isinstance(action, dict):
                    continue
                kind = action.get("type")
                if kind == "order":
                    steps.append("place")
                elif kind == "cancel":
                    steps.append("cancel_oid")
                elif kind == "cancelByCloid":
                    steps.append("cancel_cloid")
            elif url == _INFO and body.get("type") == "orderStatus":
                steps.append("status")
        return steps


class _TrackedTransport(httpx.AsyncBaseTransport):
    """Mock transport that records whether the HTTP client closed it."""

    def __init__(self, handler: object) -> None:
        self._inner = httpx.MockTransport(handler)
        self.closed = False

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        self.closed = True
        await self._inner.aclose()


async def _invoke(
    module: object,
    venue: _Venue,
    *,
    send: bool,
) -> tuple[list[object], int | None]:
    lines: list[object] = []
    reset_shared_limiters()
    code: int | None = None
    info_transport = _TrackedTransport(venue.handler)
    exchange_transport = _TrackedTransport(venue.handler)
    try:
        await module._run(
            send,
            settings=_settings(),
            output=lines.append,
            info_transport=info_transport,
            exchange_transport=exchange_transport,
        )
    except SystemExit as caught:
        code = caught.code if isinstance(caught.code, int) else 1
    finally:
        reset_shared_limiters()
    venue.info_closed = info_transport.closed
    venue.exchange_closed = exchange_transport.closed
    _assert_safe_output(lines)
    return lines, code


def test_buy_price_is_about_thirty_percent_below_the_mid_and_valid() -> None:
    module = _script()
    price = module.choose_buy_price(Decimal("46027.5"), 5)
    assert price < Decimal("46027.5")
    assert price <= Decimal("46027.5") * Decimal("0.7")
    assert is_valid_price(price, 5)


def test_size_is_rounded_up_and_notional_is_at_least_eleven() -> None:
    module = _script()
    price = Decimal("32219")
    size = module.choose_size(price, 5)
    assert is_valid_size(size, 5)
    assert size * price >= Decimal("11")
    assert size * price >= Decimal("12")


def test_redaction_hides_an_address() -> None:
    module = _script()
    address = "0x" + "ab" * 20
    assert module.redact_addresses("from " + address) == "from 0x..."


def test_script_refuses_to_send_without_the_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _script()
    seen: list[bool] = []

    async def _fake_run(send: bool) -> None:
        seen.append(send)

    monkeypatch.setattr(sys, "argv", ["place_and_cancel_testnet_order.py"])
    monkeypatch.setattr(module, "_run", _fake_run)
    module.main()
    assert seen == [False]
    assert module.wants_send(["place_and_cancel_testnet_order.py"]) is False
    assert module.wants_send(["place_and_cancel_testnet_order.py", "--send"]) is True


def test_script_rejects_any_other_argument() -> None:
    module = _script()
    with pytest.raises(SystemExit, match="only --send"):
        module.wants_send(["place_and_cancel_testnet_order.py", "--live"])


def test_script_allowlist_is_testnet_only() -> None:
    module = _script()
    assert module.ALLOWED_URLS == frozenset({_INFO, _EXCHANGE})
    with pytest.raises(SystemExit, match="not allowlisted"):
        module._require_allowed("https://api.hyperliquid.xyz/exchange")


@pytest.mark.asyncio
async def test_dry_run_reads_info_and_sends_nothing() -> None:
    module = _script()
    venue = _Venue()
    lines, code = await _invoke(module, venue, send=False)
    assert code is None
    assert venue.exchange_requests() == []
    assert venue.info_types() == ["meta", "allMids"]
    assert all(kind in _READ_TYPES for kind in venue.info_types())
    assert "dry run, nothing sent" in [str(item) for item in lines]
    assert "MATCH" in [str(item) for item in lines]


@pytest.mark.asyncio
async def test_send_success_path_places_looks_up_and_cancels_in_order() -> None:
    module = _script()
    venue = _Venue(omit_second_cloid=True, uppercase_first_cloid=True)
    lines, code = await _invoke(module, venue, send=True)
    assert code is None
    assert venue.trading_steps() == [
        "place",
        "status",
        "cancel_oid",
        "status",
        "place",
        "status",
        "cancel_cloid",
        "status",
    ]
    first_cancel = venue.exchange_requests()[1]["action"]
    second_cancel = venue.exchange_requests()[3]["action"]
    assert isinstance(first_cancel, dict) and first_cancel["type"] == "cancel"
    assert isinstance(second_cancel, dict) and second_cancel["type"] == "cancelByCloid"
    text = [str(item) for item in lines]
    assert text.count("RESTING") == 2
    assert text.count("CANCELLED") >= 2
    assert "dry run, nothing sent" not in text


@pytest.mark.asyncio
async def test_place_timeout_looks_up_once_and_cleans_up_by_client_id() -> None:
    module = _script()
    venue = _Venue(timeout_first_place=True)
    lines, code = await _invoke(module, venue, send=True)
    assert code == 1
    assert venue.place_count == 1
    status_oids = [
        body.get("oid")
        for url, body in venue.requests
        if url == _INFO and body.get("type") == "orderStatus"
    ]
    assert len(status_oids) == 1
    assert isinstance(status_oids[0], str) and status_oids[0].startswith("0x")
    cleanup = [
        body
        for body in venue.exchange_requests()
        if isinstance(body.get("action"), dict) and body["action"].get("type") == "cancelByCloid"
    ]
    assert len(cleanup) == 1
    assert "UNKNOWN" in [str(item) for item in lines]


@pytest.mark.asyncio
async def test_timeout_then_failed_lookup_still_cleans_up_by_client_id() -> None:
    module = _script()
    venue = _Venue(timeout_first_place=True, fail_status_lookup=True)
    lines, code = await _invoke(module, venue, send=True)
    text = [str(item) for item in lines]
    assert code == 1
    assert "UNKNOWN" in text
    assert "LOOKUP FAILED" in text
    assert venue.place_count == 1
    cleanup = [
        body
        for body in venue.exchange_requests()
        if isinstance(body.get("action"), dict) and body["action"].get("type") == "cancelByCloid"
    ]
    assert len(cleanup) == 1
    assert venue.info_closed is True
    assert venue.exchange_closed is True


@pytest.mark.asyncio
async def test_cleanup_cancel_failure_does_not_stop_the_second_cancel() -> None:
    module = _script()
    venue = _Venue(fail_main_cancels=True, cleanup_first_raises=True)
    lines, code = await _invoke(module, venue, send=True)
    text = [str(item) for item in lines]
    assert code is None
    assert "CANCEL FAILED" in text
    assert venue.place_count == 2
    assert venue.cancel_count >= 4
    canceled = [oid for oid, item in venue.orders.items() if item["canceled"]]
    assert len(canceled) == 1
    assert venue.info_closed is True
    assert venue.exchange_closed is True


@pytest.mark.asyncio
async def test_per_order_error_places_nothing_and_continues() -> None:
    module = _script()
    venue = _Venue(place_error_first=True)
    lines, code = await _invoke(module, venue, send=True)
    assert code is None
    assert venue.place_count == 2
    assert venue.trading_steps()[0] == "place"
    assert "ERROR" in [str(item) for item in lines]
    assert venue.trading_steps().count("place") == 2
    assert "cancel_oid" not in venue.trading_steps()[:2]


@pytest.mark.asyncio
async def test_failed_cancel_still_runs_cleanup() -> None:
    module = _script()
    venue = _Venue(fail_first_cancel=True)
    lines, code = await _invoke(module, venue, send=True)
    assert code is None
    assert "CANCEL_ERROR" in [str(item) for item in lines]
    cancel_oid_steps = [step for step in venue.trading_steps() if step == "cancel_oid"]
    assert len(cancel_oid_steps) >= 2
    assert venue.cancel_count >= 2


@pytest.mark.asyncio
async def test_client_id_mismatch_cancels_by_order_id_and_exits() -> None:
    module = _script()
    venue = _Venue(mismatch_cloid=True)
    lines, code = await _invoke(module, venue, send=True)
    assert code == 1
    assert "CLOID_MISMATCH" in [str(item) for item in lines]
    assert venue.place_count == 1
    assert "cancel_oid" in venue.trading_steps()
    assert "cancel_cloid" not in venue.trading_steps()


@pytest.mark.asyncio
async def test_without_send_never_posts_to_the_exchange() -> None:
    module = _script()
    venue = _Venue()
    _lines, code = await _invoke(module, venue, send=False)
    assert code is None
    assert venue.exchange_requests() == []
