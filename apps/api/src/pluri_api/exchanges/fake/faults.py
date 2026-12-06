"""SIMULATED FAULTS FOR THE FAKE EXCHANGE. THESE ARE NOT REAL VENUE FAILURES."""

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
        fault = Fault(kind=kind, on_call=on_call, **details)  # type: ignore[arg-type]
        self._faults[(operation, on_call)] = fault

    def take(self, operation: str) -> Fault | None:
        count = self._counts.get(operation, 0) + 1
        self._counts[operation] = count
        return self._faults.pop((operation, count), None)
