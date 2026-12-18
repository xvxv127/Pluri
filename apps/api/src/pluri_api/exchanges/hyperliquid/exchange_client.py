"""Testnet-only Hyperliquid exchange client. One send, never a retry.

The request body, signature, and any key are never logged and never put in
an error message.
"""

from __future__ import annotations

import json
import logging

import httpx

from pluri_api.domain.errors import (
    ExchangeDown,
    ExchangeRejected,
    RateLimited,
    UnknownOutcome,
    ValidationFailed,
)
from pluri_api.exchanges.hyperliquid.exchange_responses import safe_exchange_text
from pluri_api.exchanges.hyperliquid.info_client import (
    HyperliquidNetwork,
    WeightedLimiter,
    shared_limiter,
)

logger = logging.getLogger("pluri_api.hyperliquid.exchange")

TESTNET_EXCHANGE_URL = "https://api.hyperliquid-testnet.xyz/exchange"
_TIMEOUT_SECONDS = 10.0
_COOLDOWN_SECONDS = 10.0
_WEIGHT = 1


class HyperliquidExchangeClient:
    """POST one signed action to the testnet exchange URL. This client owns the HTTP client."""

    def __init__(
        self,
        network: HyperliquidNetwork,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        limiter: WeightedLimiter | None = None,
    ) -> None:
        if network is HyperliquidNetwork.MAINNET:
            raise ValidationFailed("hyperliquid exchange client is testnet only")
        if network is not HyperliquidNetwork.TESTNET:
            raise ValidationFailed("hyperliquid network is not supported")
        self.network = network
        self._url = TESTNET_EXCHANGE_URL
        self._limiter = limiter or shared_limiter(network)
        self._http = httpx.AsyncClient(
            transport=transport,
            timeout=_TIMEOUT_SECONDS,
            follow_redirects=False,
        )
        self._closed = False

    async def post_action(
        self,
        action: object,
        nonce: int,
        signature: object,
        expires_after: int | None = None,
    ) -> dict[str, object]:
        """Send one action. A timeout or unclear reply is UnknownOutcome. Never retried.

        When expires_after is given, the caller must have signed with that same
        value. Signing already supports expires_after.
        """
        if self._closed:
            raise ValidationFailed("hyperliquid exchange client is closed")
        body = _request_body(action, nonce, signature, expires_after)
        await self._limiter.acquire(_WEIGHT)
        try:
            response = await self._http.post(
                self._url,
                json=body,
                timeout=_TIMEOUT_SECONDS,
                follow_redirects=False,
            )
        except (httpx.ConnectError, httpx.ConnectTimeout):
            self._log("none")
            raise ExchangeDown("hyperliquid exchange is unavailable") from None
        except (
            httpx.TimeoutException,
            httpx.ReadError,
            httpx.WriteError,
            httpx.ProtocolError,
            httpx.NetworkError,
        ):
            self._log("none")
            raise UnknownOutcome("hyperliquid exchange outcome is unknown") from None
        except httpx.HTTPError:
            self._log("none")
            raise UnknownOutcome("hyperliquid exchange outcome is unknown") from None
        self._log(response.status_code)
        if response.status_code == 429:
            await self._limiter.penalize(_COOLDOWN_SECONDS)
            raise RateLimited("hyperliquid exchange rate limit was hit")
        if 500 <= response.status_code <= 599:
            raise UnknownOutcome("hyperliquid exchange outcome is unknown")
        if 400 <= response.status_code <= 499:
            raise ExchangeRejected(
                "hyperliquid exchange request was rejected",
                "hyperliquid",
                str(response.status_code),
            )
        if response.status_code != 200:
            raise UnknownOutcome("hyperliquid exchange outcome is unknown")
        payload = _decode_object(response.content)
        status = payload.get("status")
        if status == "ok":
            return payload
        if status == "err":
            reason = safe_exchange_text(payload.get("response"))
            raise ExchangeRejected(
                reason or "hyperliquid exchange request was rejected",
                "hyperliquid",
                "err",
            )
        raise UnknownOutcome("hyperliquid exchange outcome is unknown")

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self._http.aclose()

    def _log(self, status: int | str) -> None:
        logger.info("exchange request status=%s", status)


def _request_body(
    action: object,
    nonce: int,
    signature: object,
    expires_after: int | None = None,
) -> dict[str, object]:
    if not isinstance(action, dict):
        raise ValidationFailed("exchange action is invalid")
    if isinstance(nonce, bool) or not isinstance(nonce, int) or nonce < 0:
        raise ValidationFailed("exchange nonce is invalid")
    if not isinstance(signature, dict):
        raise ValidationFailed("exchange signature is invalid")
    if set(signature) != {"r", "s", "v"}:
        raise ValidationFailed("exchange signature is invalid")
    recovery = signature["v"]
    if recovery not in (27, 28):
        raise ValidationFailed("exchange signature is invalid")
    if not isinstance(signature["r"], str) or not isinstance(signature["s"], str):
        raise ValidationFailed("exchange signature is invalid")
    body: dict[str, object] = {
        "action": action,
        "nonce": nonce,
        "signature": {"r": signature["r"], "s": signature["s"], "v": recovery},
    }
    if expires_after is None:
        return body
    invalid_expiry = (
        isinstance(expires_after, bool)
        or not isinstance(expires_after, int)
        or expires_after < 0
    )
    if invalid_expiry:
        raise ValidationFailed("exchange expires_after is invalid")
    body["expiresAfter"] = expires_after
    return body


def _decode_object(content: bytes) -> dict[str, object]:
    try:
        payload = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise UnknownOutcome("hyperliquid exchange outcome is unknown") from None
    if not isinstance(payload, dict):
        raise UnknownOutcome("hyperliquid exchange outcome is unknown")
    return payload
