"""SIMULATED FAULTS FOR THE FAKE EXCHANGE. THESE ARE NOT REAL VENUE FAILURES.

Supported kinds, also enforced by FaultPlan.arm:

- validate_credentials, ping, list_instruments, get_balances, get_positions,
  get_open_orders, get_leverage, get_fills, get_funding_payments: DELAY, REJECT,
  RATE_LIMITED, EXCHANGE_DOWN, AUTH_FAILED, TIMEOUT_BEFORE_SEND.
- get_order_by_client_id, get_order_by_venue_id: those, plus STALE_LOOKUP.
- place_order, close_position: those, plus TIMEOUT_AFTER_SEND and PARTIAL_FILL.
- cancel_order: those, plus TIMEOUT_AFTER_SEND and FILL_BEFORE_CANCEL_RACE.
- cancel_all, set_leverage, set_tp_sl: those, plus TIMEOUT_AFTER_SEND.

A fault with account_ref counts calls for that account only. A fault without
account_ref counts every account together. times is how many consecutive
matching calls fire, starting at on_call. times=None keeps firing until clear().
"""

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from pluri_api.domain.money import parse_decimal


class FaultKind(StrEnum):
    """A simulated failure a test can arm. Nothing here contacts a venue."""

    DELAY = "DELAY"
    TIMEOUT_BEFORE_SEND = "TIMEOUT_BEFORE_SEND"
    TIMEOUT_AFTER_SEND = "TIMEOUT_AFTER_SEND"
    REJECT = "REJECT"
    RATE_LIMITED = "RATE_LIMITED"
    EXCHANGE_DOWN = "EXCHANGE_DOWN"
    AUTH_FAILED = "AUTH_FAILED"
    PARTIAL_FILL = "PARTIAL_FILL"
    FILL_BEFORE_CANCEL_RACE = "FILL_BEFORE_CANCEL_RACE"
    STALE_LOOKUP = "STALE_LOOKUP"


def _positive_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be positive")
    return value


def _check_fault_fields(
    on_call: object,
    delay_seconds: object,
    fill_fraction: object,
    retry_after: object,
    stale_lookups: object,
    times: object,
    account_ref: object,
) -> tuple[Decimal, Decimal]:
    """Reject floats and out-of-range fault settings. Used by Fault and arm()."""
    if isinstance(on_call, bool) or not isinstance(on_call, int) or on_call < 1:
        raise ValueError("on_call starts at 1")
    if times is not None and (isinstance(times, bool) or not isinstance(times, int) or times < 1):
        raise ValueError("times must be at least 1")
    if account_ref is not None and not isinstance(account_ref, str):
        raise TypeError("account_ref must be a string or None")
    delay = parse_decimal(delay_seconds)
    fraction = parse_decimal(fill_fraction)
    if delay < 0:
        raise ValueError("delay_seconds must not be negative")
    if not (Decimal("0") < fraction < Decimal("1")):
        raise ValueError("fill_fraction must be greater than 0 and less than 1")
    _positive_int(retry_after, "retry_after")
    _positive_int(stale_lookups, "stale_lookups")
    return delay, fraction


@dataclass(frozen=True)
class Fault:
    """One simulated fault for an operation.

    on_call is the first 1-based matching call that fires. times is how many
    consecutive matching calls fire from there. None keeps firing until the
    plan is cleared. account_ref limits the count to one account.

    STALE_LOOKUP is a deliberate hazard for engine tests: order lookup returns
    None for the next stale_lookups lookups even though the order exists.
    """

    kind: FaultKind
    on_call: int
    delay_seconds: Decimal = Decimal("0")
    exchange_code: str = "SIMULATED"
    exchange_text: str = "SIMULATED reject"
    retry_after: int = 1
    fill_fraction: Decimal = Decimal("0.5")
    stale_lookups: int = 1
    account_ref: str | None = None
    times: int | None = 1

    def __post_init__(self) -> None:
        delay, fraction = _check_fault_fields(
            self.on_call,
            self.delay_seconds,
            self.fill_fraction,
            self.retry_after,
            self.stale_lookups,
            self.times,
            self.account_ref,
        )
        object.__setattr__(self, "delay_seconds", delay)
        object.__setattr__(self, "fill_fraction", fraction)


_COMMON_KINDS = frozenset(
    {
        FaultKind.DELAY,
        FaultKind.REJECT,
        FaultKind.RATE_LIMITED,
        FaultKind.EXCHANGE_DOWN,
        FaultKind.AUTH_FAILED,
        FaultKind.TIMEOUT_BEFORE_SEND,
    }
)

# Kinds each operation handles. arm() rejects any other combination.
SUPPORTED_KINDS: dict[str, frozenset[FaultKind]] = {
    "validate_credentials": _COMMON_KINDS,
    "ping": _COMMON_KINDS,
    "list_instruments": _COMMON_KINDS,
    "get_balances": _COMMON_KINDS,
    "get_positions": _COMMON_KINDS,
    "get_open_orders": _COMMON_KINDS,
    "get_leverage": _COMMON_KINDS,
    "get_fills": _COMMON_KINDS,
    "get_funding_payments": _COMMON_KINDS,
    "get_order_by_client_id": _COMMON_KINDS | frozenset({FaultKind.STALE_LOOKUP}),
    "get_order_by_venue_id": _COMMON_KINDS | frozenset({FaultKind.STALE_LOOKUP}),
    "place_order": _COMMON_KINDS
    | frozenset({FaultKind.TIMEOUT_AFTER_SEND, FaultKind.PARTIAL_FILL}),
    "close_position": _COMMON_KINDS
    | frozenset({FaultKind.TIMEOUT_AFTER_SEND, FaultKind.PARTIAL_FILL}),
    "cancel_order": _COMMON_KINDS
    | frozenset({FaultKind.TIMEOUT_AFTER_SEND, FaultKind.FILL_BEFORE_CANCEL_RACE}),
    "cancel_all": _COMMON_KINDS | frozenset({FaultKind.TIMEOUT_AFTER_SEND}),
    "set_leverage": _COMMON_KINDS | frozenset({FaultKind.TIMEOUT_AFTER_SEND}),
    "set_tp_sl": _COMMON_KINDS | frozenset({FaultKind.TIMEOUT_AFTER_SEND}),
}

_FaultKey = tuple[str, str | None, int]


class FaultPlan:
    """Arms simulated faults by operation, account and 1-based call number.

    Call numbers count attempts that are not idempotent replays. The second
    new place_order is on_call=2. A repeated client order id does not count
    and does not create another order.

    Two counters are kept. A fault with account_ref advances only when that
    account calls. A fault with account_ref None advances on every account.
    """

    def __init__(self) -> None:
        self._faults: dict[_FaultKey, Fault] = {}
        self._global_counts: dict[str, int] = {}
        self._account_counts: dict[tuple[str, str], int] = {}

    def arm(self, operation: str, on_call: int, kind: FaultKind, **details: object) -> None:
        if operation not in SUPPORTED_KINDS:
            names = ", ".join(sorted(SUPPORTED_KINDS))
            raise ValueError(f"unknown operation {operation}; valid names: {names}")
        if kind not in SUPPORTED_KINDS[operation]:
            raise ValueError(f"operation {operation} does not support fault kind {kind}")
        raw = dict(details)
        delay = raw.get("delay_seconds", Decimal("0"))
        fraction = raw.get("fill_fraction", Decimal("0.5"))
        retry_after = raw.get("retry_after", 1)
        stale_lookups = raw.get("stale_lookups", 1)
        times = raw.get("times", 1)
        account_ref = raw.get("account_ref")
        delay, fraction = _check_fault_fields(
            on_call,
            delay,
            fraction,
            retry_after,
            stale_lookups,
            times,
            account_ref,
        )
        raw["delay_seconds"] = delay
        raw["fill_fraction"] = fraction
        fault = Fault(kind=kind, on_call=on_call, **raw)  # type: ignore[arg-type]
        key = (operation, fault.account_ref, fault.on_call)
        if key in self._faults:
            raise ValueError(
                f"a fault is already armed for {operation}"
                f" account {fault.account_ref} on_call {fault.on_call}"
            )
        self._faults[key] = fault

    def take(self, operation: str, account_ref: str) -> Fault | None:
        """Count this call and return the fault that fires, if any."""
        if not isinstance(account_ref, str):
            raise TypeError("account_ref must be a string")
        global_count = self._global_counts.get(operation, 0) + 1
        self._global_counts[operation] = global_count
        account_key = (operation, account_ref)
        account_count = self._account_counts.get(account_key, 0) + 1
        self._account_counts[account_key] = account_count
        matches: list[tuple[_FaultKey, Fault, int]] = []
        for key, fault in self._faults.items():
            op, scoped, _on_call = key
            if op != operation:
                continue
            if scoped is None:
                number = global_count
            elif scoped == account_ref:
                number = account_count
            else:
                continue
            if _covers(fault, number):
                matches.append((key, fault, number))
        if not matches:
            return None
        # An account-specific fault wins over a global one on the same call.
        key, fault, number = max(
            matches,
            key=lambda item: (item[1].account_ref is not None, item[1].on_call),
        )
        if fault.times is not None and number >= fault.on_call + fault.times - 1:
            del self._faults[key]
        return fault

    def clear(self, operation: str | None = None) -> None:
        """Remove armed faults, either all of them or one operation."""
        if operation is None:
            self._faults.clear()
            return
        self._faults = {key: fault for key, fault in self._faults.items() if key[0] != operation}

    def count(self, operation: str, account_ref: str | None = None) -> int:
        """Attempts counted so far. account_ref selects that account; otherwise global."""
        if account_ref is None:
            return self._global_counts.get(operation, 0)
        return self._account_counts.get((operation, account_ref), 0)

    def supported_kinds(self, operation: str | None = None) -> frozenset[FaultKind]:
        """Kinds from the support table. All of them when operation is omitted."""
        if operation is None:
            return frozenset(kind for kinds in SUPPORTED_KINDS.values() for kind in kinds)
        return SUPPORTED_KINDS.get(operation, frozenset())

    def remaining(self) -> list[Fault]:
        """Faults that can still fire, including ones with times=None."""
        return [self._faults[key] for key in _sorted_keys(self._faults)]

    def assert_all_consumed(self) -> None:
        """Raise if a finite fault never finished firing. times=None is ignored."""
        pending = [fault for fault in self.remaining() if fault.times is not None]
        if not pending:
            return
        lines: list[str] = []
        for key in _sorted_keys(self._faults):
            fault = self._faults[key]
            if fault.times is None:
                continue
            operation, _account, on_call = key
            lines.append(f"{operation} on_call={on_call} kind={fault.kind}")
        raise AssertionError("armed faults never fired: " + "; ".join(lines))


def _covers(fault: Fault, number: int) -> bool:
    if number < fault.on_call:
        return False
    if fault.times is None:
        return True
    return number < fault.on_call + fault.times


def _sorted_keys(faults: dict[_FaultKey, Fault]) -> list[_FaultKey]:
    return sorted(faults, key=lambda key: (key[0], key[1] or "", key[2]))
