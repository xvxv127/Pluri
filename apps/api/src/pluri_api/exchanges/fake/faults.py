"""SIMULATED FAULTS FOR THE FAKE EXCHANGE. THESE ARE NOT REAL VENUE FAILURES.

Supported kinds, also enforced by FaultPlan.arm:

- validate_credentials, ping, list_instruments, get_balances, get_positions,
  get_open_orders, get_fills, get_funding_payments: DELAY, REJECT,
  RATE_LIMITED, EXCHANGE_DOWN, AUTH_FAILED, TIMEOUT_BEFORE_SEND.
- get_order_by_client_id: those, plus STALE_LOOKUP.
- place_order, close_position: those, plus TIMEOUT_AFTER_SEND and PARTIAL_FILL.
- cancel_order: those, plus TIMEOUT_AFTER_SEND and FILL_BEFORE_CANCEL_RACE.
- cancel_all, set_leverage, set_tp_sl: those, plus TIMEOUT_AFTER_SEND.
"""

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum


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


@dataclass(frozen=True)
class Fault:
    """One simulated fault for a single call number of one operation.

    STALE_LOOKUP is a deliberate hazard for engine tests: get_order_by_client_id
    returns None for the next stale_lookups lookups even though the order exists.
    """

    kind: FaultKind
    on_call: int
    delay_seconds: Decimal = Decimal("0")
    exchange_code: str = "SIMULATED"
    exchange_text: str = "SIMULATED reject"
    retry_after: int = 1
    fill_fraction: Decimal = Decimal("0.5")
    stale_lookups: int = 1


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
    "get_fills": _COMMON_KINDS,
    "get_funding_payments": _COMMON_KINDS,
    "get_order_by_client_id": _COMMON_KINDS | frozenset({FaultKind.STALE_LOOKUP}),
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


class FaultPlan:
    """Arms simulated faults by operation name and 1-based call number.

    Call numbers count attempts that are not idempotent replays. The second
    new place_order is on_call=2. A repeated client order id does not count
    and does not create another order.
    """

    def __init__(self) -> None:
        self._faults: dict[tuple[str, int], Fault] = {}
        self._counts: dict[str, int] = {}

    def arm(self, operation: str, on_call: int, kind: FaultKind, **details: object) -> None:
        if on_call < 1:
            raise ValueError("on_call starts at 1")
        supported = SUPPORTED_KINDS.get(operation)
        if supported is None or kind not in supported:
            raise AssertionError(f"operation {operation} does not support fault kind {kind}")
        fault = Fault(kind=kind, on_call=on_call, **details)  # type: ignore[arg-type]
        self._faults[(operation, on_call)] = fault

    def take(self, operation: str) -> Fault | None:
        count = self._counts.get(operation, 0) + 1
        self._counts[operation] = count
        return self._faults.pop((operation, count), None)

    def assert_all_consumed(self) -> None:
        """Raise if any armed fault was never taken."""
        if not self._faults:
            return
        pending = [
            f"{operation} on_call={on_call} kind={fault.kind}"
            for (operation, on_call), fault in sorted(self._faults.items())
        ]
        raise AssertionError("armed faults never fired: " + "; ".join(pending))
