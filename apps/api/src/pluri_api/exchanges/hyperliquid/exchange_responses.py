"""Pure parsers for Hyperliquid exchange action replies.

An unrecognised placement or cancel answer is UnknownOutcome. The order may
exist, so that answer must never be treated as a failure.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal

from pluri_api.domain.errors import UnknownOutcome
from pluri_api.domain.money import parse_decimal

_ADDRESS = re.compile(r"(?i)0x[0-9a-f]{40}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_MAX_REASON = 200


@dataclass(frozen=True)
class Resting:
    oid: int
    cloid: str | None


@dataclass(frozen=True)
class Filled:
    oid: int
    total_size: Decimal
    average_price: Decimal
    cloid: str | None


@dataclass(frozen=True)
class Error:
    message: str


@dataclass(frozen=True)
class Waiting:
    """The venue reported waitingForFill."""


@dataclass(frozen=True)
class Success:
    """The venue reported a successful cancel."""


OrderOutcome = Resting | Filled | Error | Waiting
CancelOutcome = Success | Error


def safe_exchange_text(value: object) -> str:
    """Limit a venue reason and hide addresses. Control characters are removed."""
    if not isinstance(value, str):
        text = ""
    else:
        text = _CONTROL.sub("", value)
        text = _ADDRESS.sub("0x...", text)
    if len(text) > _MAX_REASON:
        return text[:_MAX_REASON]
    return text


def parse_order_response(raw: object, expected_count: int) -> list[OrderOutcome]:
    """One outcome per order. The status count must equal expected_count."""
    statuses = _statuses(raw, "order", expected_count)
    return [_order_status(item) for item in statuses]


def parse_cancel_response(raw: object, expected_count: int) -> list[CancelOutcome]:
    """One outcome per cancel. The status count must equal expected_count."""
    statuses = _statuses(raw, "cancel", expected_count)
    return [_cancel_status(item) for item in statuses]


def parse_update_leverage_response(raw: object) -> None:
    """A clear updateLeverage success is status ok and response type default."""
    if not isinstance(raw, dict) or raw.get("status") != "ok":
        raise UnknownOutcome("hyperliquid exchange response could not be read")
    response = raw.get("response")
    if not isinstance(response, dict) or response.get("type") != "default":
        raise UnknownOutcome("hyperliquid exchange response could not be read")


def _statuses(raw: object, expected_type: str, expected_count: int) -> list[object]:
    if (
        isinstance(expected_count, bool)
        or not isinstance(expected_count, int)
        or expected_count < 1
    ):
        raise UnknownOutcome("hyperliquid exchange response could not be read")
    if not isinstance(raw, dict):
        raise UnknownOutcome("hyperliquid exchange response could not be read")
    if raw.get("status") != "ok":
        raise UnknownOutcome("hyperliquid exchange response could not be read")
    response = raw.get("response")
    if not isinstance(response, dict) or response.get("type") != expected_type:
        raise UnknownOutcome("hyperliquid exchange response could not be read")
    data = response.get("data")
    if not isinstance(data, dict):
        raise UnknownOutcome("hyperliquid exchange response could not be read")
    statuses = data.get("statuses")
    if not isinstance(statuses, list) or len(statuses) != expected_count:
        raise UnknownOutcome("hyperliquid exchange response could not be read")
    return statuses


def _order_status(item: object) -> OrderOutcome:
    if item == "waitingForFill":
        return Waiting()
    if not isinstance(item, dict) or len(item) != 1:
        raise UnknownOutcome("hyperliquid exchange response could not be read")
    if "resting" in item:
        body = item["resting"]
        oid, cloid = _oid_and_cloid(body, extra_ok=frozenset({"oid", "cloid"}))
        return Resting(oid, cloid)
    if "filled" in item:
        body = item["filled"]
        if not isinstance(body, dict):
            raise UnknownOutcome("hyperliquid exchange response could not be read")
        allowed = frozenset({"oid", "cloid", "totalSz", "avgPx"})
        if set(body) - allowed or "totalSz" not in body or "avgPx" not in body:
            raise UnknownOutcome("hyperliquid exchange response could not be read")
        oid, cloid = _oid_and_cloid(body, extra_ok=allowed)
        return Filled(oid, _decimal_string(body["totalSz"]), _decimal_string(body["avgPx"]), cloid)
    if "error" in item:
        return Error(safe_exchange_text(item["error"]))
    raise UnknownOutcome("hyperliquid exchange response could not be read")


def _cancel_status(item: object) -> CancelOutcome:
    if item == "success":
        return Success()
    if isinstance(item, dict) and set(item) == {"error"}:
        return Error(safe_exchange_text(item["error"]))
    raise UnknownOutcome("hyperliquid exchange response could not be read")


def _oid_and_cloid(body: object, extra_ok: frozenset[str]) -> tuple[int, str | None]:
    if not isinstance(body, dict) or "oid" not in body or set(body) - extra_ok:
        raise UnknownOutcome("hyperliquid exchange response could not be read")
    oid = body["oid"]
    if isinstance(oid, bool) or not isinstance(oid, int) or oid < 0:
        raise UnknownOutcome("hyperliquid exchange response could not be read")
    if "cloid" not in body or body["cloid"] is None:
        return oid, None
    cloid = body["cloid"]
    if not isinstance(cloid, str) or cloid == "":
        raise UnknownOutcome("hyperliquid exchange response could not be read")
    return oid, cloid


def _decimal_string(value: object) -> Decimal:
    if not isinstance(value, str):
        raise UnknownOutcome("hyperliquid exchange response could not be read")
    try:
        number = parse_decimal(value)
    except (TypeError, ValueError):
        raise UnknownOutcome("hyperliquid exchange response could not be read") from None
    if not number.is_finite():
        raise UnknownOutcome("hyperliquid exchange response could not be read")
    return number
