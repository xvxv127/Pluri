from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from datetime import datetime
from decimal import Decimal

from pluri_api.domain.enums import MarginMode, PositionSide
from pluri_api.domain.errors import NotSupported, TradingError
from pluri_api.domain.models import (
    Balance,
    CancelAllResult,
    DomainModel,
    ExchangeOrder,
    Fill,
    FundingPayment,
    Instrument,
    LeverageSetting,
    OrderIntent,
    Position,
    ShortId,
    Text,
)
from pluri_api.exchanges.capabilities import ExchangeCapabilities
from pluri_api.exchanges.events import AccountEvent
from pluri_api.exchanges.rate_limits import RateLimitConfig
from pluri_api.exchanges.session import AdapterSession


class CredentialCheck(DomainModel):
    """Result of checking a key. Withdrawal is reported, never requested.

    external_account_ref is the venue's own account identifier, such as a wallet
    address or user id. It is used to enforce one exchange account per platform user.
    """

    ok: bool
    withdrawal_permission_detected: bool | None
    permissions: list[Text]
    external_account_ref: Text
    message: Text


class ExchangeAdapter(ABC):
    """Translate between Pluri and one venue. An adapter contains no business logic.

    place_order, close_position, and cancel_order must never retry
    internally. A timeout or any unclear result raises UnknownOutcome; the caller
    resolves it by looking the order up with the client order id. cancel_all
    never retries. It raises a TradingError only when nothing was sent. Once any
    send has happened it returns a per-order result. Adapters never
    log secrets, request signatures, or full request bodies. Adapters never
    present simulated data as real. Money values are Decimal, never binary floats.

    Every public method raises only TradingError subclasses; translate venue
    exceptions with map_error before they leave the adapter. Error messages never
    contain secrets. Every network call has a bounded timeout configured in the
    adapter. asyncio.CancelledError must never be swallowed: a cancelled in-flight
    placement is treated as UNKNOWN by the engine.

    Adapters send our client order id in the venue's format with a reversible
    mapping, so get_order_by_client_id can find an order Pluri placed. A venue
    that cannot do this must declare supports_client_order_id False, and the
    engine refuses to trade there. An order the venue reports without a client
    id is still a real order. get_order_by_venue_id looks it up by the venue's
    own id. None from either lookup is not proof that an order was not placed.

    For place_order and close_position, ExchangeDown and ValidationFailed MUST
    mean the request provably never reached the exchange; an adapter that cannot
    prove that must raise UnknownOutcome instead.

    A read-only adapter declares capabilities.read_only and raises NotSupported
    from every write method and from subscribe_private. The trading engine must
    never send orders to a read-only adapter.

    For a venue whose market_order_style is IOC_LIMIT_WITH_SLIPPAGE, the adapter
    derives the protective limit price from live venue data and the intent's
    max_slippage_bps, rounds it per the venue's rules, and raises ValidationFailed
    if it cannot. That derivation is a translation step, not business logic.
    """

    @property
    @abstractmethod
    def exchange_code(self) -> str:
        """Stable venue code this adapter translates, for example 'hyperliquid' or 'mexc'."""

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
        external_account_ref is the venue account id used to keep one exchange
        account per platform user.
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
        """Return every current position from the venue.

        Follow pagination until the result is complete. A silently truncated list
        is a contract violation; if the full list cannot be read, raise a TradingError.
        """

    @abstractmethod
    async def get_open_orders(self, session: AdapterSession) -> list[ExchangeOrder]:
        """Return every order the venue still considers open.

        Follow pagination until the result is complete. A silently truncated list
        is a contract violation; if the full list cannot be read, raise a TradingError.
        """

    @abstractmethod
    async def get_order_by_client_id(
        self,
        session: AdapterSession,
        instrument: Instrument,
        client_order_id: str,
    ) -> ExchangeOrder | None:
        """Look up one order by our client order id.

        The id is sent in the venue's format through a reversible mapping, so this
        lookup can find the order that place_order submitted. None means the venue
        reports no such order, and callers must never treat that alone as proof
        that an order was not placed; placement safety rules apply. A timeout or
        an unclear answer raises UnknownOutcome, it does not return None.
        """

    @abstractmethod
    async def get_order_by_venue_id(
        self,
        session: AdapterSession,
        instrument: Instrument,
        venue_order_id: str,
    ) -> ExchangeOrder | None:
        """Look up one order by the venue's own order id.

        None means the venue reports no such order, and callers must never treat
        that alone as proof that an order was not placed; placement safety rules
        apply. A timeout or an unclear answer raises UnknownOutcome, it does not
        return None.
        """

    @abstractmethod
    async def get_fills(self, session: AdapterSession, since: datetime) -> list[Fill]:
        """Return every fill at or after since, using the venue's trade history.

        Follow pagination until the result is complete. A silently truncated list
        is a contract violation; if the full list cannot be read, raise a TradingError.
        """

    @abstractmethod
    async def get_funding_payments(
        self,
        session: AdapterSession,
        since: datetime,
    ) -> list[FundingPayment]:
        """Return every funding payment at or after since. Amounts are Decimal.

        Follow pagination until the result is complete. A silently truncated list
        is a contract violation; if the full list cannot be read, raise a TradingError.
        """

    @abstractmethod
    async def place_order(self, session: AdapterSession, intent: OrderIntent) -> ExchangeOrder:
        """Submit the intent once. Never retry. An unclear result raises UnknownOutcome.

        place_order must be idempotent per client order id inside this adapter's
        process. A second call with an id the adapter already submitted never
        sends a second order. It returns the existing order, or raises
        UnknownOutcome while the outcome is unresolved, or ValidationFailed when
        the same id comes with different parameters. Concurrent calls with the
        same id share one request.

        If the intent has take_profit or stop_loss and the venue's tp_sl_style is not
        ATTACHED_TO_ORDER, raise ValidationFailed. The engine then places them through
        set_tp_sl and handles any failure itself.
        """

    @abstractmethod
    async def cancel_order(
        self,
        session: AdapterSession,
        instrument: Instrument,
        client_order_id: str,
    ) -> ExchangeOrder:
        """Cancel one order once. Never retry. An unclear result raises UnknownOutcome.

        If the order is already in a terminal state, return that final state and do
        not raise.
        """

    @abstractmethod
    async def cancel_all(
        self,
        session: AdapterSession,
        instrument: Instrument | None,
    ) -> CancelAllResult:
        """Cancel open orders once. None means every instrument. Never retry.

        Raise a TradingError only when nothing was sent: the open-orders read
        failed, or validation, auth, rate limit, or a connect failure happened
        before the first send. Once any send has happened, never raise. Return
        the full per-order result. Use UNKNOWN for an unclear send and set
        conclusive_after_ms. Use NOT_SENT for orders whose batch was never sent.
        A venue with nothing open returns an empty items list.
        """

    @abstractmethod
    async def close_position(
        self,
        session: AdapterSession,
        instrument: Instrument,
        quantity: Decimal | None,
        client_order_id: str,
        position_side: PositionSide | None = None,
        max_slippage_bps: int | None = None,
    ) -> ExchangeOrder:
        """Submit one reduce-only close. Never retry.

        quantity None means the full position read from the venue at call time.
        position_side is required in HEDGE position mode; raise ValidationFailed when
        it is missing there. In ONE_WAY mode it may be None. An unclear result
        raises UnknownOutcome.

        Venues that close with a native market order may ignore max_slippage_bps.
        Venues that close with an IOC limit, such as Hyperliquid, require it and
        raise ValidationFailed with zero sends when it is None. No venue may
        invent a default cap.

        ExchangeDown and ValidationFailed MUST mean the close provably never
        reached the exchange. An adapter that cannot prove that must raise
        UnknownOutcome instead. A timeout or any other unclear result is
        UnknownOutcome.
        """

    async def get_leverage(
        self,
        session: AdapterSession,
        instrument: Instrument,
    ) -> LeverageSetting:
        """Read the live leverage and margin mode for one instrument.

        Read-only. Adapters that cannot read leverage raise NotSupported.
        An unparsable or mismatching reply must raise a TradingError, never a guess.
        """
        raise NotSupported("get_leverage")

    @abstractmethod
    async def set_leverage(
        self,
        session: AdapterSession,
        instrument: Instrument,
        leverage: int,
        margin_mode: MarginMode,
    ) -> None:
        """Set leverage and margin mode for the instrument. Do not place an order.

        Return only after the venue has confirmed the change. An unclear result
        raises UnknownOutcome and must not be reported as success.
        """

    @abstractmethod
    async def set_tp_sl(
        self,
        session: AdapterSession,
        instrument: Instrument,
        take_profit: Decimal | None,
        stop_loss: Decimal | None,
        tp_client_order_id: ShortId | None = None,
        sl_client_order_id: ShortId | None = None,
    ) -> list[ExchangeOrder]:
        """Set take-profit and stop-loss. None means that side is omitted.

        Return only after the venue has confirmed. An unclear result raises
        UnknownOutcome and must not be reported as success. The returned list is
        the trigger orders created or modified. An empty list is allowed only when
        the venue attaches them to a position without separate orders.
        """

    @abstractmethod
    async def subscribe_private(self, session: AdapterSession) -> AsyncIterator[AccountEvent]:
        """Stream private account events the venue actually sends.

        A reconnect that missed messages yields ConnectionEvent
        RECONNECTED_WITH_GAP. Do not invent events to fill a gap.
        """
        if False:
            yield  # pragma: no cover

    @abstractmethod
    async def aclose(self) -> None:
        """Release network resources held by this adapter. Safe to call more than once."""

    @abstractmethod
    def map_error(self, exc: Exception) -> TradingError:
        """Translate a venue failure into our error taxonomy. Never swallow it.

        This method is synchronous. A timeout or connection loss after a request was
        sent maps to UnknownOutcome. An unrecognised failure maps to a TradingError
        subclass, not to None and not to a bare Exception. Do not catch
        asyncio.CancelledError here.
        """
