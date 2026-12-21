"""Read-only ledger fetch for the watcher. Failures become ExchangeDown."""

from __future__ import annotations

import asyncio
from typing import Protocol

from pluri_api.domain.errors import ExchangeDown


class _InfoClient(Protocol):
    async def post_info(self, request_type: str, **params: object) -> object:
        """Send one allowlisted info request."""


class HyperliquidLedgerReader:
    """Fetch userNonFundingLedgerUpdates. CancelledError is left alone."""

    def __init__(self, info: _InfoClient) -> None:
        self._info = info

    async def fetch(self, address: str, start_ms: int) -> object:
        try:
            return await self._info.post_info(
                "userNonFundingLedgerUpdates",
                user=address,
                startTime=start_ms,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            raise ExchangeDown("ledger read failed") from None
