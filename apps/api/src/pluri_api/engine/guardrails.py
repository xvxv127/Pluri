"""OPEN-order guardrails. Read-only. A failed read is never a pass.

Reason codes only. Prices, sizes, and ids are never logged.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

from pluri_api.domain.enums import OrderType
from pluri_api.domain.models import Instrument, Position
from pluri_api.domain.money import actual_notional
from pluri_api.engine.models import Leg
from pluri_api.engine.presend import CHECK_FAILED, READ_TIMEOUT_S, PreSendResult
from pluri_api.engine.resend import PreflightResult
from pluri_api.engine.specs import LegSpec, OrderSpec
from pluri_api.exchanges.session import AdapterSession

PRICE_UNAVAILABLE = "PRICE_UNAVAILABLE"
PRICE_STALE = "PRICE_STALE"
PRICE_SOURCES_DISAGREE = "PRICE_SOURCES_DISAGREE"
ORDER_TOO_LARGE = "ORDER_TOO_LARGE"
ACCOUNT_EXPOSURE_TOO_LARGE = "ACCOUNT_EXPOSURE_TOO_LARGE"
LIMIT_PRICE_TOO_FAR = "LIMIT_PRICE_TOO_FAR"
SLIPPAGE_TOO_WIDE = "SLIPPAGE_TOO_WIDE"

_BPS = Decimal("10000")

Clock = Callable[[], float]


@dataclass(frozen=True)
class GuardrailConfig:
    max_order_notional_usd: Decimal = Decimal("10000")
    max_account_notional_usd: Decimal = Decimal("50000")
    max_limit_distance_bps: int = 500
    max_source_gap_bps: int = 100
    max_price_age_s: int = 15


@dataclass(frozen=True)
class ReferencePrices:
    oracle: Decimal | None
    mid: Decimal | None
    fetched_at: float


class ReferencePriceSource(Protocol):
    async def prices_for(self, instrument: Instrument) -> ReferencePrices:
        """Return oracle, mid, and fetch time for one instrument. No sending."""


class PositionReader(Protocol):
    async def get_positions(self, session: AdapterSession) -> list[Position]:
        """Read current positions. This port cannot place or cancel."""


class GuardrailPreflightChecker:
    """Refuse an OPEN order that is too big or whose price is not sane."""

    def __init__(
        self,
        prices: ReferencePriceSource,
        positions: PositionReader,
        config: GuardrailConfig | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._prices = prices
        self._positions = positions
        self._config = config if config is not None else GuardrailConfig()
        self._clock = clock if clock is not None else time.time

    async def check(self, spec: OrderSpec, session: AdapterSession) -> PreflightResult:
        if spec.reduce_only:
            return PreflightResult(ok=True, reason_code="")
        try:
            return await self._check_open(spec, session)
        except Exception:
            return PreflightResult(ok=False, reason_code=PRICE_UNAVAILABLE)

    async def _check_open(self, spec: OrderSpec, session: AdapterSession) -> PreflightResult:
        order_prices = await self._fresh_prices(spec.instrument)
        if isinstance(order_prices, PreflightResult):
            return order_prices
        reference = order_prices
        order_notional = actual_notional(
            spec.quantity, reference, spec.instrument.contract_multiplier
        )
        if order_notional > self._config.max_order_notional_usd:
            return PreflightResult(ok=False, reason_code=ORDER_TOO_LARGE)
        exposure = await self._account_notional(session)
        if isinstance(exposure, PreflightResult):
            return exposure
        if exposure + order_notional > self._config.max_account_notional_usd:
            return PreflightResult(ok=False, reason_code=ACCOUNT_EXPOSURE_TOO_LARGE)
        if spec.order_type is OrderType.LIMIT:
            if spec.limit_price is None:
                return PreflightResult(ok=False, reason_code=LIMIT_PRICE_TOO_FAR)
            distance = _distance_bps(spec.limit_price, reference)
            if distance > self._config.max_limit_distance_bps:
                return PreflightResult(ok=False, reason_code=LIMIT_PRICE_TOO_FAR)
        if spec.order_type is OrderType.MARKET:
            slippage = spec.max_slippage_bps
            if slippage is None or slippage > self._config.max_limit_distance_bps:
                return PreflightResult(ok=False, reason_code=SLIPPAGE_TOO_WIDE)
        return PreflightResult(ok=True, reason_code="")

    async def _fresh_prices(self, instrument: Instrument) -> Decimal | PreflightResult:
        prices = await self._prices.prices_for(instrument)
        oracle = prices.oracle
        mid = prices.mid
        if not _positive(oracle) or not _positive(mid):
            return PreflightResult(ok=False, reason_code=PRICE_UNAVAILABLE)
        age = self._clock() - prices.fetched_at
        if age > self._config.max_price_age_s:
            return PreflightResult(ok=False, reason_code=PRICE_STALE)
        if _distance_bps(mid, oracle) > self._config.max_source_gap_bps:
            return PreflightResult(ok=False, reason_code=PRICE_SOURCES_DISAGREE)
        return oracle

    async def _account_notional(self, session: AdapterSession) -> Decimal | PreflightResult:
        try:
            positions = await self._positions.get_positions(session)
        except Exception:
            return PreflightResult(ok=False, reason_code=CHECK_FAILED)
        if not isinstance(positions, list):
            return PreflightResult(ok=False, reason_code=CHECK_FAILED)
        total = Decimal("0")
        for item in positions:
            if not isinstance(item, Position):
                return PreflightResult(ok=False, reason_code=CHECK_FAILED)
            reference = await self._fresh_prices(item.instrument)
            if isinstance(reference, PreflightResult):
                return reference
            total += actual_notional(
                item.size, reference, item.instrument.contract_multiplier
            )
        return total


class GuardrailPreSendChecker:
    """Adapt the OPEN guardrail checker to the executor pre-send protocol."""

    def __init__(
        self,
        checker: GuardrailPreflightChecker,
        read_timeout_s: float = READ_TIMEOUT_S,
    ) -> None:
        self._checker = checker
        self._read_timeout_s = read_timeout_s

    async def check(
        self,
        leg: Leg,
        spec: LegSpec,
        session: AdapterSession,
        adapter: object,
    ) -> PreSendResult:
        del leg, adapter
        if not isinstance(spec, OrderSpec):
            return PreSendResult(ok=False, reason_code=CHECK_FAILED)
        try:
            result = await asyncio.wait_for(
                self._checker.check(spec, session),
                timeout=self._read_timeout_s,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            return PreSendResult(ok=False, reason_code=CHECK_FAILED)
        return PreSendResult(ok=result.ok, reason_code=result.reason_code)


def _positive(value: Decimal | None) -> bool:
    return isinstance(value, Decimal) and value.is_finite() and value > 0


def _distance_bps(price: Decimal, reference: Decimal) -> Decimal:
    return (abs(price - reference) / reference) * _BPS
