"""Encode and decode watcher cursors. A bad payload never becomes an empty cursor."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

from pluri_api.domain.errors import ValidationFailed
from pluri_api.exchanges.hyperliquid.state_events import StakingSnapshot
from pluri_api.watch.agent_watch import AgentCursor
from pluri_api.watch.cursor import LedgerCursor
from pluri_api.watch.staking_watch import StakingCursor
from pluri_api.watch.vault_watch import VaultCursor

_VERSION = 1
_LIST_LIMIT = 1000
_WATCHERS = frozenset({"LEDGER", "AGENTS", "STAKING", "VAULTS"})


def encode(cursor: object) -> dict[str, object]:
    if isinstance(cursor, LedgerCursor):
        return {
            "v": _VERSION,
            "since_ms": cursor.since_ms,
            "boundary_keys": sorted(cursor.boundary_keys),
            "unplaced_seen": list(cursor.unplaced_seen),
            "consecutive_failures": cursor.consecutive_failures,
            "blind_reported": cursor.blind_reported,
        }
    if isinstance(cursor, AgentCursor):
        return {
            "v": _VERSION,
            "reported_keys": list(cursor.reported_keys),
            "missing_key": cursor.missing_key,
            "consecutive_failures": cursor.consecutive_failures,
            "blind_reported": cursor.blind_reported,
        }
    if isinstance(cursor, StakingCursor):
        last = None
        if cursor.last is not None:
            last = {
                "delegated": str(cursor.last.delegated),
                "undelegated": str(cursor.last.undelegated),
                "total_pending_withdrawal": str(cursor.last.total_pending_withdrawal),
                "n_pending_withdrawals": cursor.last.n_pending_withdrawals,
            }
        return {
            "v": _VERSION,
            "last": last,
            "consecutive_failures": cursor.consecutive_failures,
            "blind_reported": cursor.blind_reported,
        }
    if isinstance(cursor, VaultCursor):
        return {
            "v": _VERSION,
            "known": list(cursor.known),
            "baselined": cursor.baselined,
            "consecutive_failures": cursor.consecutive_failures,
            "blind_reported": cursor.blind_reported,
        }
    raise ValidationFailed("cursor type is not supported")


def decode(watcher: str, payload: object) -> object:
    if watcher not in _WATCHERS:
        raise ValidationFailed("watcher is not supported")
    data = _object(payload)
    if data.get("v") != _VERSION:
        raise ValidationFailed("cursor version is not supported")
    if watcher == "LEDGER":
        return _ledger(data)
    if watcher == "AGENTS":
        return _agents(data)
    if watcher == "STAKING":
        return _staking(data)
    return _vaults(data)


def _ledger(data: dict[str, object]) -> LedgerCursor:
    _exact_keys(
        data,
        {
            "v",
            "since_ms",
            "boundary_keys",
            "unplaced_seen",
            "consecutive_failures",
            "blind_reported",
        },
    )
    return LedgerCursor(
        since_ms=_plain_int(data["since_ms"], minimum=0),
        boundary_keys=set(_str_list(data["boundary_keys"])),
        unplaced_seen={key: None for key in _str_list(data["unplaced_seen"])},
        consecutive_failures=_plain_int(data["consecutive_failures"], minimum=0),
        blind_reported=_plain_bool(data["blind_reported"]),
    )


def _agents(data: dict[str, object]) -> AgentCursor:
    _exact_keys(
        data,
        {"v", "reported_keys", "missing_key", "consecutive_failures", "blind_reported"},
    )
    missing = data["missing_key"]
    if missing is not None and (not isinstance(missing, str) or missing == ""):
        raise ValidationFailed("cursor field is invalid")
    return AgentCursor(
        reported_keys={key: None for key in _str_list(data["reported_keys"])},
        missing_key=missing,
        consecutive_failures=_plain_int(data["consecutive_failures"], minimum=0),
        blind_reported=_plain_bool(data["blind_reported"]),
    )


def _staking(data: dict[str, object]) -> StakingCursor:
    _exact_keys(data, {"v", "last", "consecutive_failures", "blind_reported"})
    last_raw = data["last"]
    last = None
    if last_raw is not None:
        snap = _object(last_raw)
        _exact_keys(
            snap,
            {
                "delegated",
                "undelegated",
                "total_pending_withdrawal",
                "n_pending_withdrawals",
            },
        )
        last = StakingSnapshot(
            delegated=_decimal_str(snap["delegated"]),
            undelegated=_decimal_str(snap["undelegated"]),
            total_pending_withdrawal=_decimal_str(snap["total_pending_withdrawal"]),
            n_pending_withdrawals=_plain_int(snap["n_pending_withdrawals"], minimum=0),
        )
    return StakingCursor(
        last=last,
        consecutive_failures=_plain_int(data["consecutive_failures"], minimum=0),
        blind_reported=_plain_bool(data["blind_reported"]),
    )


def _vaults(data: dict[str, object]) -> VaultCursor:
    _exact_keys(data, {"v", "known", "baselined", "consecutive_failures", "blind_reported"})
    return VaultCursor(
        known={key: None for key in _str_list(data["known"])},
        baselined=_plain_bool(data["baselined"]),
        consecutive_failures=_plain_int(data["consecutive_failures"], minimum=0),
        blind_reported=_plain_bool(data["blind_reported"]),
    )


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValidationFailed("cursor payload is invalid")
    return value


def _exact_keys(data: dict[str, object], expected: set[str]) -> None:
    if set(data) != expected:
        raise ValidationFailed("cursor payload is invalid")


def _plain_int(value: object, *, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValidationFailed("cursor field is invalid")
    return value


def _plain_bool(value: object) -> bool:
    if not isinstance(value, bool):
        raise ValidationFailed("cursor field is invalid")
    return value


def _str_list(value: object) -> list[str]:
    if not isinstance(value, list) or len(value) > _LIST_LIMIT:
        raise ValidationFailed("cursor field is invalid")
    found: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str) or item == "" or item in seen:
            raise ValidationFailed("cursor field is invalid")
        seen.add(item)
        found.append(item)
    return found


def _decimal_str(value: object) -> Decimal:
    if not isinstance(value, str):
        raise ValidationFailed("cursor field is invalid")
    try:
        number = Decimal(value)
    except (InvalidOperation, ValueError):
        raise ValidationFailed("cursor field is invalid") from None
    if not number.is_finite():
        raise ValidationFailed("cursor field is invalid")
    return number
