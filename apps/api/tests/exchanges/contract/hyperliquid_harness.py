"""Contract harness for the read-only Hyperliquid adapter. No network and no key."""

import hashlib
from decimal import Decimal

from pydantic import SecretStr
from tests.exchanges.hyperliquid.fixture_info import FixtureInfo

from pluri_api.domain.enums import ExchangeEnvironment, PositionMode
from pluri_api.domain.errors import UnknownOutcome
from pluri_api.domain.models import Instrument
from pluri_api.exchanges.base import ExchangeAdapter
from pluri_api.exchanges.hyperliquid.adapter import HyperliquidAdapter
from pluri_api.exchanges.hyperliquid.info_client import HyperliquidNetwork
from pluri_api.exchanges.hyperliquid.instruments import parse_universe
from pluri_api.exchanges.session import AdapterSession

_ADDRESS = "0x" + "11" * 20
_SECRET = "hl-readonly-secret-do-not-leak"


class HyperliquidReadHarness:
    """Serves the committed testnet fixtures. It cannot place or cancel."""

    def __init__(self) -> None:
        self._info = FixtureInfo()

    @property
    def name(self) -> str:
        return "hyperliquid-read"

    def make_adapter(self) -> ExchangeAdapter:
        self._info = FixtureInfo()
        return HyperliquidAdapter(HyperliquidNetwork.TESTNET, _ADDRESS, self._info)

    def make_session(self, account_ref: str) -> AdapterSession:
        return AdapterSession(
            account_ref=account_ref,
            exchange_code="hyperliquid",
            environment=ExchangeEnvironment.TESTNET,
            secrets={"ignored": SecretStr(_SECRET)},
        )

    def secret_values(self) -> list[str]:
        return [_SECRET]

    def account_position_mode(self, account_ref: str) -> PositionMode:
        if account_ref == "":
            raise ValueError("account_ref is required")
        return PositionMode.ONE_WAY

    def seed_account(self, account_ref: str, balance: Decimal) -> None:
        raise AssertionError("the read-only harness cannot seed a balance")

    def make_session_with_withdrawal_permission(self) -> AdapterSession | None:
        return None

    def instruments(self) -> list[Instrument]:
        raw = self._info.meta
        if not isinstance(raw, dict):
            raise AssertionError("meta fixture must be an object")
        return [item.instrument for item in parse_universe(raw)]

    def set_market(self, symbol: str, mid_price: Decimal, spread: Decimal) -> None:
        return None

    def client_id(self, label: str) -> str:
        """First 32 hex characters of sha256(label), lowercase.

        Hyperliquid client ids in this suite are 32 lowercase hex characters.
        """
        return hashlib.sha256(label.encode()).hexdigest()[:32]

    def advance_past_conclusive(self, error: UnknownOutcome) -> None:
        del error

    @property
    def fault_injector(self):
        return None
