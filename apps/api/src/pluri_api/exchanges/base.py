from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from datetime import datetime
from decimal import Decimal

from pluri_api.domain.enums import MarginMode
from pluri_api.domain.errors import TradingError
from pluri_api.domain.models import (
    Balance,
    DomainModel,
    ExchangeOrder,
    Fill,
    FundingPayment,
    Instrument,
    OrderIntent,
    Position,
    Text,
)
from pluri_api.exchanges.capabilities import ExchangeCapabilities
from pluri_api.exchanges.events import AccountEvent
from pluri_api.exchanges.rate_limits import RateLimitConfig
from pluri_api.exchanges.session import AdapterSession


class CredentialCheck(DomainModel):
    """Result of checking a key. Withdrawal is reported, never requested."""

    ok: bool
    withdrawal_permission_detected: bool | None
    permissions: list[Text]
    message: Text


class ExchangeAdapter(ABC):
    """Translate between Pluri and one venue. An adapter contains no business logic.

    place_order, close_position, cancel_order, and cancel_all must never retry
    internally. A timeout or any unclear result raises UnknownOutcome; the caller
    resolves it by looking the order up with the client order id. Adapters never
    log secrets, request signatures, or full request bodies. Adapters never
    present simulated data as real. Money values are Decimal, never binary floats.
    """

    @property
    @abstractmethod
    def exchange_code(self) -> str:
        """Stable venue code this adapter translates, for example 'hl'."""

    @property
    @abstractmethod
    def capabilities(self) -> ExchangeCapabilities:
        """Static capabilities of this venue. Not a network call."""

    @property
    @abstractmethod
    def rate_limits(self) -> RateLimitConfig:
        """Declared rate limits and default operation weights. Not a limiter."""

    @abstractmethod
    async def validate_credentials(self, session: AdapterSession) -> CredentialCheck:
        """Check the key can trade. Do not ask the venue for withdrawal permission.

        withdrawal_permission_detected is True or False when the venue reports it,
        and None when the venue cannot tell. permissions lists what the key has.
        """

    @abstractmethod
    async def ping(self, session: AdapterSession) -> None:
        """Confirm the session can reach the venue. Do not place or cancel an order."""

    @abstractmethod
    async def list_instruments(self, session: AdapterSession) -> list[Instrument]:
        """Return instruments this account can trade, using the venue's own data."""

    @abstractmethod
    async def get_balances(self, session: AdapterSession) -> list[Balance]:
        """Return current balances from the venue. Do not invent a zero balance."""

    @abstractmethod
    async def get_positions(self, session: AdapterSession) -> list[Position]:
        """Return current positions from the venue."""

    @abstractmethod
    async def get_open_orders(self, session: AdapterSession) -> list[ExchangeOrder]:
        """Return orders the venue still considers open."""

    @abstractmethod
    async def get_order_by_client_id(
        self,
        session: AdapterSession,
        instrument: Instrument,
        client_order_id: str,
    ) -> ExchangeOrder | None:
        """Look up one order by our client order id.

        Return None only when the venue confirms that the order does not exist.
        A timeout or an unclear answer raises UnknownOutcome, it does not return None.
        """

    @abstractmethod
    async def get_fills(self, session: AdapterSession, since: datetime) -> list[Fill]:
        """Return fills at or after since, using the venue's trade history."""

    @abstractmethod
    async def get_funding_payments(
        self,
        session: AdapterSession,
        since: datetime,
    ) -> list[FundingPayment]:
        """Return funding payments at or after since. Amounts are Decimal."""

    @abstractmethod
    async def place_order(self, session: AdapterSession, intent: OrderIntent) -> ExchangeOrder:
        """Submit the intent once. Never retry. An unclear result raises UnknownOutcome."""

    @abstractmethod
    async def cancel_order(
        self,
        session: AdapterSession,
        instrument: Instrument,
        client_order_id: str,
    ) -> ExchangeOrder:
        """Cancel one order once. Never retry. An unclear result raises UnknownOutcome."""

    @abstractmethod
    async def cancel_all(
        self,
        session: AdapterSession,
        instrument: Instrument | None,
    ) -> list[ExchangeOrder]:
        """Cancel open orders once. None means every instrument. Never retry.

        An unclear result raises UnknownOutcome.
        """

    @abstractmethod
    async def close_position(
        self,
        session: AdapterSession,
        instrument: Instrument,
        quantity: Decimal | None,
        client_order_id: str,
    ) -> ExchangeOrder:
        """Submit one reduce-only close. Never retry.

        quantity None means the full position read from the venue at call time.
        An unclear result raises UnknownOutcome.
        """

    @abstractmethod
    async def set_leverage(
        self,
        session: AdapterSession,
        instrument: Instrument,
        leverage: int,
        margin_mode: MarginMode,
    ) -> None:
        """Set leverage and margin mode for the instrument. Do not place an order."""

    @abstractmethod
    async def set_tp_sl(
        self,
        session: AdapterSession,
        instrument: Instrument,
        take_profit: Decimal | None,
        stop_loss: Decimal | None,
    ) -> None:
        """Set take-profit and stop-loss prices. None means that side is omitted."""

    @abstractmethod
    async def subscribe_private(self, session: AdapterSession) -> AsyncIterator[AccountEvent]:
        """Stream private account events the venue actually sends.

        A reconnect that missed messages yields ConnectionEvent
        RECONNECTED_WITH_GAP. Do not invent events to fill a gap.
        """
        if False:
            yield  # pragma: no cover

    @abstractmethod
    async def map_error(self, exc: Exception) -> TradingError:
        """Translate a venue failure into our error taxonomy. Never swallow it.

        A timeout or connection loss after a request was sent maps to UnknownOutcome.
        An unrecognised failure maps to a TradingError subclass, not to None and not
        to a bare Exception.
        """
