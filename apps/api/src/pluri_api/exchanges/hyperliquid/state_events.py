"""Parse staking and vault replies for the state watcher. Read-only. No network."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from pluri_api.domain.errors import ValidationFailed

# VERIFY: the only capture of userVaultEquities is an empty list. The item shape
# is not confirmed. An item is accepted only when it is an object with a string
# vaultAddress.
VAULT_ITEM_SHAPE_CONFIRMED = False


@dataclass(frozen=True)
class StakingSnapshot:
    """One delegatorSummary. Amounts are Decimal parsed from strings."""

    delegated: Decimal
    undelegated: Decimal
    total_pending_withdrawal: Decimal
    n_pending_withdrawals: int


def parse_staking_summary(raw: object) -> StakingSnapshot:
    """Parse delegatorSummary. Any other shape is a parse failure."""
    if not isinstance(raw, dict):
        raise ValidationFailed("delegatorSummary is not an object")
    return StakingSnapshot(
        delegated=_decimal_string(raw.get("delegated"), "delegated"),
        undelegated=_decimal_string(raw.get("undelegated"), "undelegated"),
        total_pending_withdrawal=_decimal_string(
            raw.get("totalPendingWithdrawal"),
            "totalPendingWithdrawal",
        ),
        n_pending_withdrawals=_plain_int(raw.get("nPendingWithdrawals"), "nPendingWithdrawals"),
    )


def parse_vault_equities(raw: object) -> list[str]:
    """Parse userVaultEquities. Each item must be an object with a string vaultAddress."""
    if not isinstance(raw, list):
        raise ValidationFailed("userVaultEquities is not a list")
    found: list[str] = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValidationFailed("userVaultEquities item is not an object")
        address = item.get("vaultAddress")
        if not isinstance(address, str) or address == "":
            raise ValidationFailed("userVaultEquities item has no vault address")
        found.append(address.lower())
    return found


def _decimal_string(value: object, field: str) -> Decimal:
    del field
    if not isinstance(value, str):
        raise ValidationFailed("staking amount is not a decimal string")
    try:
        number = Decimal(value)
    except (InvalidOperation, ValueError):
        raise ValidationFailed("staking amount is not a decimal string") from None
    if not number.is_finite():
        raise ValidationFailed("staking amount is not a decimal string")
    return number


def _plain_int(value: object, field: str) -> int:
    del field
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationFailed("staking count is not a whole number")
    return value
