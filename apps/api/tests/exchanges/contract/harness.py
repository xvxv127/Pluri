"""Shared shape for an adapter contract test.

Another exchange reuses every test by implementing this harness and adding an
instance to the harness list. Tests talk only to the harness, never to a
venue client.
"""

from decimal import Decimal
from typing import Protocol

from pluri_api.domain.enums import PositionMode
from pluri_api.domain.errors import UnknownOutcome
from pluri_api.domain.models import Instrument
from pluri_api.exchanges.base import ExchangeAdapter
from pluri_api.exchanges.session import AdapterSession


class FaultInjector(Protocol):
    """Simulated failures. Absent when the adapter cannot fake them.

    arm_* targets the next call of that operation. Pass account_ref to count
    only that account. call_count is how many times the operation was attempted.
    """

    def supported_kinds(self, operation: str | None = None) -> frozenset[str]:
        """Fault kind names. Pass an operation to limit the set to that call."""

    def supports(self, operation: str, kind: str) -> bool:
        """Whether this operation accepts that fault kind."""

    def arm_timeout_after_send(self, operation: str, account_ref: str | None = None) -> None:
        """The next call does the work, then the outcome is unknown."""

    def arm_timeout_before_send(self, operation: str, account_ref: str | None = None) -> None:
        """The next call fails before anything is sent."""

    def arm_reject(self, operation: str, account_ref: str | None = None) -> None:
        """The next call is rejected by the venue."""

    def arm_rate_limit(self, operation: str, account_ref: str | None = None) -> None:
        """The next call is rate limited."""

    def arm_partial_fill(
        self,
        operation: str,
        fraction: Decimal,
        account_ref: str | None = None,
    ) -> None:
        """The next order fills only the given fraction of its quantity."""

    def arm_stale_lookup(self, count: int, account_ref: str | None = None) -> None:
        """The next lookup misses an existing order `count` times."""

    def arm_auth_failure(self, operation: str, account_ref: str | None = None) -> None:
        """The next call fails authentication."""

    def arm_exchange_down(self, operation: str, account_ref: str | None = None) -> None:
        """The next call finds the venue down."""

    def arm_delay(self, operation: str, seconds: Decimal, account_ref: str | None = None) -> None:
        """The next call waits the simulated seconds before continuing."""

    def disconnect_with_gap(self, drop_events: bool = False) -> None:
        """The next private stream reports a reconnect that missed messages.

        drop_events discards events already waiting, then yields only the gap.
        """

    async def wait_until_delay_started(self, operation: str) -> None:
        """Wait until a delayed call is inside its simulated sleep.

        The sleep callable receives only a duration, so it cannot name the
        operation that is waiting. This returns when any delay is waiting.
        """

    def release_delays(self) -> None:
        """Let every delayed call continue.

        After this, later delays on the same adapter do not block.
        make_adapter() resets that so the next adapter waits again.
        """

    def call_count(self, operation: str, account_ref: str | None = None) -> int:
        """Attempts of this operation. account_ref limits the count to one account."""


class ContractHarness(Protocol):
    """Builds one adapter under test and the market it trades against."""

    @property
    def name(self) -> str:
        """Short name used to tell harnesses apart in test output."""

    def make_adapter(self) -> ExchangeAdapter:
        """Return a fresh adapter. Faults armed earlier do not carry over."""

    def make_session(self, account_ref: str) -> AdapterSession:
        """A testnet session for one account. Secrets stay inside the session."""

    def secret_values(self) -> list[str]:
        """Secret strings planted in sessions. Tests assert they never appear."""

    def account_position_mode(self, account_ref: str) -> PositionMode:
        """The position mode that account is actually using."""

    def seed_account(self, account_ref: str, balance: Decimal) -> None:
        """Set that account's margin balance before an order is sent."""

    def make_session_with_withdrawal_permission(self) -> AdapterSession | None:
        """A session whose key is marked as allowed to withdraw, or None."""

    def instruments(self) -> list[Instrument]:
        """At least one instrument the adapter can trade."""

    def set_market(self, symbol: str, mid_price: Decimal, spread: Decimal) -> None:
        """Prepare a market so orders can be priced. Applies to the current adapter."""

    def client_id(self, label: str) -> str:
        """Turn a test label into the client order id this adapter accepts."""

    @property
    def fault_injector(self) -> FaultInjector | None:
        """None when this adapter cannot simulate faults. Tests that need it skip."""

    def advance_past_conclusive(self, error: UnknownOutcome) -> None:
        """Move the harness clock to error.conclusive_after_ms when that helps a retry.

        Default harnesses do nothing. A harness whose adapter waits for a
        conclusive time may advance its clock so a later lookup can finish.
        """
        return None
