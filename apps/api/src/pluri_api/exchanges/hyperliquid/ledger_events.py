"""Parse Hyperliquid non-funding ledger replies. Read-only. No network."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from pydantic import field_validator

from pluri_api.domain.errors import ValidationFailed
from pluri_api.domain.models import DomainModel
from pluri_api.domain.money import DecimalValue

# VERIFY by testnet capture. Only internalTransfer has been seen in a real reply.
UNVERIFIED_TYPE_NAMES = frozenset(
    {
        "deposit",
        "withdraw",
        "subAccountTransfer",
        "spotTransfer",
        "vaultCreate",
        "vaultDeposit",
        "vaultWithdraw",
        "vaultDistribution",
        "vaultLeaderCommission",
        "liquidation",
        "rewardsClaim",
        "accountClassTransfer",
        "spotGenesis",
        "accountActivationGas",
        "perpDexClassTransfer",
        "deployGasAuction",
    }
)


class LedgerRecord(DomainModel):
    """One ledger item. parse_ok False means the item could not be read safely."""

    time_ms: int
    hash: str
    delta_type: str
    usdc: DecimalValue | None = None
    user: str | None = None
    destination: str | None = None
    vault: str | None = None
    parse_ok: bool

    @field_validator("time_ms", mode="before")
    @classmethod
    def time_is_plain_int(cls, value: object) -> object:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("time_ms must be a whole number")
        return value

    @field_validator("usdc", mode="before")
    @classmethod
    def usdc_rejects_binary(cls, value: object) -> object:
        if isinstance(value, float):
            raise ValueError("usdc must not be a binary float")
        return value


def parse_ledger_reply(raw: object) -> list[LedgerRecord]:
    """Parse a ledger reply. A non-list reply fails closed."""
    if not isinstance(raw, list):
        raise ValidationFailed("ledger reply is not a list")
    return [_parse_item(item) for item in raw]


def _parse_item(item: object) -> LedgerRecord:
    if not isinstance(item, dict):
        return _bad_record()
    time_ms = item.get("time")
    delta = item.get("delta")
    if isinstance(time_ms, bool) or not isinstance(time_ms, int):
        return _bad_record()
    if not isinstance(delta, dict) or not isinstance(delta.get("type"), str) or delta["type"] == "":
        return _bad_record(time_ms=time_ms)
    hash_value = item.get("hash")
    hash_text = hash_value if isinstance(hash_value, str) else ""
    usdc, amount_ok = _parse_amount(delta)
    return LedgerRecord(
        time_ms=time_ms,
        hash=hash_text,
        delta_type=delta["type"],
        usdc=usdc,
        user=_lower_text(delta.get("user")),
        destination=_lower_text(delta.get("destination")),
        vault=_lower_text(delta.get("vault")),
        parse_ok=amount_ok,
    )


def _bad_record(time_ms: int = 0) -> LedgerRecord:
    return LedgerRecord(
        time_ms=time_ms,
        hash="",
        delta_type="",
        usdc=None,
        user=None,
        destination=None,
        vault=None,
        parse_ok=False,
    )


def _parse_amount(delta: dict[str, Any]) -> tuple[Decimal | None, bool]:
    if "usdc" not in delta or delta["usdc"] is None:
        return None, True
    value = delta["usdc"]
    if not isinstance(value, str):
        return None, False
    try:
        return Decimal(value), True
    except (InvalidOperation, ValueError):
        return None, False


def _lower_text(value: object) -> str | None:
    if not isinstance(value, str) or value == "":
        return None
    return value.lower()
