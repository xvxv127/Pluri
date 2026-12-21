"""Read-only client for the Hyperliquid info endpoint.

Only POST /info is possible. There is no path to /exchange, no signing, and no
private key. One weighted limiter is shared by every client on a network.

The shared limiters belong to the application's single event loop and must not
be used across loops.
"""

import asyncio
import json
import logging
import math
import random
import threading
import time
from collections.abc import Awaitable, Callable
from enum import StrEnum
from types import MappingProxyType

import httpx

from pluri_api.domain.errors import ExchangeDown, ExchangeRejected, RateLimited, ValidationFailed

logger = logging.getLogger("pluri_api.hyperliquid.info")

_OFFICIAL_WEIGHT_PER_MINUTE = 1200
_DEFAULT_CAPACITY = 1000
_DEFAULT_MAX_WAIT_SECONDS = 30.0
_DEFAULT_COOLDOWN_SECONDS = 10.0
_TIMEOUT_SECONDS = 10.0
_MAX_RETRIES = 2

_WEIGHT_TWO = frozenset(
    {
        "clearinghouseState",
        "spotClearinghouseState",
        "l2Book",
        "allMids",
        "orderStatus",
    }
)
_PAGED = frozenset(
    {
        "userFills",
        "userFillsByTime",
        "historicalOrders",
        "userFunding",
    }
)
ALLOWED_INFO_TYPES = frozenset(
    _WEIGHT_TWO
    | _PAGED
    | {
        "meta",
        "metaAndAssetCtxs",
        "spotMeta",
        "frontendOpenOrders",
        "userFees",
        "userRateLimit",
        "extraAgents",
        "subAccounts",
        "userAbstraction",
        # Read-only. Official info rate-limit page gives weight 2 only to a short
        # list and 20 to all others. activeAssetData is not confirmed on that
        # short list, so 20 is the conservative value. VERIFY.
        "activeAssetData",
        # Read-only. Weight is not named on the official page, assumed 20, VERIFY.
        "userNonFundingLedgerUpdates",
        # Read-only. Weight is not named on the official page, assumed 20, VERIFY.
        "delegatorSummary",
        "userVaultEquities",
    }
)

Clock = Callable[[], float]
Sleep = Callable[[float], Awaitable[None]]
RandomSource = Callable[[], float]


class HyperliquidNetwork(StrEnum):
    """The only two info URLs this client can call."""

    TESTNET = "TESTNET"
    MAINNET = "MAINNET"


INFO_URLS = MappingProxyType(
    {
        HyperliquidNetwork.TESTNET: "https://api.hyperliquid-testnet.xyz/info",
        HyperliquidNetwork.MAINNET: "https://api.hyperliquid.xyz/info",
    }
)


class WeightedLimiter:
    """Token bucket. Refill is capacity/60 tokens per second. Extra charges may go negative."""

    def __init__(
        self,
        *,
        capacity: int = _DEFAULT_CAPACITY,
        max_wait_seconds: float = _DEFAULT_MAX_WAIT_SECONDS,
        clock: Clock | None = None,
        sleep: Sleep | None = None,
    ) -> None:
        if isinstance(capacity, bool) or not isinstance(capacity, int):
            raise ValidationFailed("info rate limit capacity must be from 1 to 1200")
        if capacity < 1 or capacity > _OFFICIAL_WEIGHT_PER_MINUTE:
            raise ValidationFailed("info rate limit capacity must be from 1 to 1200")
        if isinstance(max_wait_seconds, bool) or not isinstance(max_wait_seconds, int | float):
            raise ValidationFailed("info rate limit wait must be a non-negative number of seconds")
        if max_wait_seconds < 0:
            raise ValidationFailed("info rate limit wait must be a non-negative number of seconds")
        self.capacity = capacity
        self.max_wait_seconds = float(max_wait_seconds)
        self._clock = clock or time.monotonic
        self._sleep = sleep or asyncio.sleep
        self._tokens = float(capacity)
        self._updated_at = self._clock()
        self._lock = asyncio.Lock()

    async def acquire(self, weight: int) -> None:
        """Wait until weight tokens are available. Raise instead of waiting too long.

        Sleep happens after the lock is released, so other tasks can charge or read
        the bucket while this one is waiting.
        """
        _require_weight(weight)
        while True:
            async with self._lock:
                self._refill(self._clock())
                if self._tokens >= weight:
                    self._tokens -= weight
                    return
                wait = (weight - self._tokens) / (self.capacity / 60)
                if wait > self.max_wait_seconds:
                    raise RateLimited("hyperliquid info rate limit wait is too long")
            await self._sleep(wait)

    async def penalize(self, cooldown_seconds: float) -> None:
        """Drop the bucket after an HTTP 429. A deeper deficit is left as it is."""
        if (
            isinstance(cooldown_seconds, bool)
            or not isinstance(cooldown_seconds, int | float)
            or cooldown_seconds <= 0
        ):
            raise ValidationFailed("info rate limit cooldown must be a positive number of seconds")
        floor = -(self.capacity / 60) * float(cooldown_seconds)
        async with self._lock:
            self._refill(self._clock())
            if floor < self._tokens:
                self._tokens = floor

    async def charge(self, weight: int) -> None:
        """Take tokens after a response. The balance may fall below zero."""
        _require_weight(weight)
        async with self._lock:
            self._refill(self._clock())
            self._tokens -= weight

    async def available(self) -> float:
        """Current tokens after refill. Tests use this to check the shared bucket."""
        async with self._lock:
            self._refill(self._clock())
            return self._tokens

    def _refill(self, now: float) -> None:
        elapsed = now - self._updated_at
        if elapsed <= 0:
            return
        added = elapsed * (self.capacity / 60)
        self._tokens = min(float(self.capacity), self._tokens + added)
        self._updated_at = now


_limiters: dict[HyperliquidNetwork, WeightedLimiter] = {}
_registry_guard = threading.Lock()


def shared_limiter(
    network: HyperliquidNetwork,
    *,
    capacity: int = _DEFAULT_CAPACITY,
    max_wait_seconds: float = _DEFAULT_MAX_WAIT_SECONDS,
    clock: Clock | None = None,
    sleep: Sleep | None = None,
) -> WeightedLimiter:
    """Return the process-wide limiter for this network. The first caller configures it."""
    if not isinstance(network, HyperliquidNetwork):
        raise ValidationFailed("hyperliquid network is not supported")
    with _registry_guard:
        existing = _limiters.get(network)
        if existing is not None:
            return existing
        created = WeightedLimiter(
            capacity=capacity,
            max_wait_seconds=max_wait_seconds,
            clock=clock,
            sleep=sleep,
        )
        _limiters[network] = created
        return created


def reset_shared_limiters() -> None:
    """Drop the process-wide limiters. Tests call this so cases do not share a bucket."""
    with _registry_guard:
        _limiters.clear()


def info_weight(request_type: str, item_count: int | None = None) -> int:
    """Upfront weight, plus ceil(item_count / 20) for the paged types once the count is known.

    The base weights are conservative. VERIFY them against the official rate-limit page.
    The per-item extra is also conservative. VERIFY.
    """
    if request_type not in ALLOWED_INFO_TYPES:
        raise ValidationFailed("info request type is not allowed")
    base = 2 if request_type in _WEIGHT_TWO else 20
    if item_count is None:
        return base
    if isinstance(item_count, bool) or not isinstance(item_count, int) or item_count < 0:
        raise ValidationFailed("info item count must be a non-negative integer")
    if request_type not in _PAGED:
        return base
    return base + math.ceil(item_count / 20)


class HyperliquidInfoClient:
    """POST the fixed info URL for one network. The caller owns the HTTP client."""

    def __init__(
        self,
        network: HyperliquidNetwork,
        http: httpx.AsyncClient,
        *,
        limiter: WeightedLimiter | None = None,
        capacity: int = _DEFAULT_CAPACITY,
        max_wait_seconds: float = _DEFAULT_MAX_WAIT_SECONDS,
        clock: Clock | None = None,
        sleep: Sleep | None = None,
        random_source: RandomSource | None = None,
        cooldown_seconds: float = _DEFAULT_COOLDOWN_SECONDS,
    ) -> None:
        if not isinstance(network, HyperliquidNetwork):
            raise ValidationFailed("hyperliquid network is not supported")
        if network not in INFO_URLS:
            raise ValidationFailed("hyperliquid network is not supported")
        if (
            isinstance(cooldown_seconds, bool)
            or not isinstance(cooldown_seconds, int | float)
            or cooldown_seconds <= 0
        ):
            raise ValidationFailed("info rate limit cooldown must be a positive number of seconds")
        self.network = network
        self._http = http
        self._url = INFO_URLS[network]
        self._sleep = sleep or asyncio.sleep
        self._random = random_source or random.random
        self._cooldown = float(cooldown_seconds)
        self._limiter = limiter or shared_limiter(
            network,
            capacity=capacity,
            max_wait_seconds=max_wait_seconds,
            clock=clock,
            sleep=self._sleep,
        )

    async def post_info(self, request_type: str, **params: object) -> object:
        """Send one allowlisted info request and return the decoded JSON value."""
        if request_type not in ALLOWED_INFO_TYPES or "type" in params:
            raise ValidationFailed("info request type is not allowed")
        if request_type == "activeAssetData":
            _require_active_asset_params(params)
        body = {"type": request_type, **params}
        response, _retries = await self._send(request_type, body, info_weight(request_type))
        try:
            payload = json.loads(response.content.decode("utf-8"))
        except ValueError:
            raise ExchangeDown("hyperliquid info response was not valid JSON") from None
        extra = _extra_weight(request_type, payload)
        if extra > 0:
            await self._limiter.charge(extra)
        return payload

    async def _send(
        self,
        request_type: str,
        body: dict[str, object],
        weight: int,
    ) -> tuple[httpx.Response, int]:
        retries = 0
        while True:
            await self._limiter.acquire(weight)
            started = time.perf_counter()
            try:
                response = await self._http.post(
                    self._url,
                    json=body,
                    timeout=_TIMEOUT_SECONDS,
                    follow_redirects=False,
                )
            except (httpx.TimeoutException, httpx.NetworkError, httpx.ProtocolError):
                self._log(request_type, "none", started, retries)
                if retries >= _MAX_RETRIES:
                    raise ExchangeDown("hyperliquid info is unavailable") from None
                await self._sleep(self._backoff(retries))
                retries += 1
                continue
            except (httpx.RequestError, httpx.InvalidURL):
                self._log(request_type, "none", started, retries)
                raise ExchangeDown("hyperliquid info is unavailable") from None
            self._log(request_type, response.status_code, started, retries)
            if 300 <= response.status_code < 400:
                raise ExchangeRejected(
                    "hyperliquid info redirect was not followed",
                    "hyperliquid",
                    str(response.status_code),
                )
            if response.status_code == 429:
                await self._limiter.penalize(self._cooldown)
                raise RateLimited("hyperliquid info rate limit was hit")
            if 500 <= response.status_code <= 599:
                if retries >= _MAX_RETRIES:
                    raise ExchangeDown("hyperliquid info is unavailable")
                await self._sleep(self._backoff(retries))
                retries += 1
                continue
            if 400 <= response.status_code <= 499:
                raise ExchangeRejected(
                    "hyperliquid info request was rejected",
                    "hyperliquid",
                    str(response.status_code),
                )
            if response.status_code != 200:
                raise ExchangeDown("hyperliquid info is unavailable")
            return response, retries

    def _backoff(self, retry_index: int) -> float:
        """Doubling delay. random() of 0 keeps the delay exactly on the base."""
        sample = self._random()
        if isinstance(sample, bool) or not isinstance(sample, int | float):
            sample = 0.0
        bounded = min(1.0, max(0.0, float(sample)))
        base = 0.25 * (2**retry_index)
        return base * (1 + bounded)

    def _log(self, request_type: str, status: int | str, started: float, retries: int) -> None:
        duration_ms = int((time.perf_counter() - started) * 1000)
        logger.info(
            "info request type=%s status=%s duration_ms=%s retries=%s",
            request_type,
            status,
            duration_ms,
            retries,
        )


def _require_weight(weight: int) -> None:
    if isinstance(weight, bool) or not isinstance(weight, int) or weight <= 0:
        raise ValidationFailed("info rate limit weight must be a positive integer")


def _require_active_asset_params(params: dict[str, object]) -> None:
    if set(params) != {"user", "coin"}:
        raise ValidationFailed("info activeAssetData parameters are invalid")
    user = params["user"]
    coin = params["coin"]
    if not isinstance(user, str) or not _is_address(user):
        raise ValidationFailed("info activeAssetData user is not a wallet address")
    if not isinstance(coin, str) or coin == "" or not _coin_is_plain(coin):
        raise ValidationFailed("info activeAssetData coin is invalid")


def _is_address(value: str) -> bool:
    if len(value) != 42 or not value.startswith("0x"):
        return False
    return all(character in "0123456789abcdefABCDEF" for character in value[2:])


def _coin_is_plain(coin: str) -> bool:
    return all(
        not character.isspace() and ord(character) >= 32 and ord(character) != 127
        for character in coin
    )


def _extra_weight(request_type: str, payload: object) -> int:
    if request_type not in _PAGED:
        return 0
    count = len(payload) if isinstance(payload, list) else 0
    return info_weight(request_type, count) - info_weight(request_type)
