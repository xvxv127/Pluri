"""Canonical request fingerprint. Plan quantities and prices are excluded."""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal

from pluri_api.orders.plan import OrderRequestDraft


def request_fingerprint(draft: OrderRequestDraft) -> str:
    payload = {
        "account_ids": sorted(str(account_id) for account_id in draft.account_ids),
        "environment": draft.environment,
        "exchange_code": draft.exchange_code,
        "limit_price": _plain(draft.limit_price),
        "max_slippage_bps": draft.max_slippage_bps,
        "notional_usd": _plain(draft.notional_usd),
        "order_type": draft.order_type.value,
        "side": draft.side.value,
        "symbol": draft.symbol,
        "time_in_force": draft.time_in_force.value,
    }
    canonical = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _plain(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return format(value, "f")
