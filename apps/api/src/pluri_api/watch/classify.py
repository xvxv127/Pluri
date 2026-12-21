"""Classify one parsed ledger record. Unknown types fail closed."""

from __future__ import annotations

from pluri_api.exchanges.hyperliquid.ledger_events import UNVERIFIED_TYPE_NAMES, LedgerRecord
from pluri_api.watch.models import Severity, WatchKind

KNOWN_TYPES = UNVERIFIED_TYPE_NAMES | frozenset({"internalTransfer"})

_BOOKKEEPING = frozenset(
    {
        "rewardsClaim",
        "spotGenesis",
        "accountActivationGas",
        "deployGasAuction",
        "accountClassTransfer",
        "perpDexClassTransfer",
    }
)


def classify(record: LedgerRecord, own_address: str) -> tuple[WatchKind, Severity]:
    if not record.parse_ok:
        return WatchKind.UNPARSEABLE, Severity.HIGH
    if record.delta_type not in KNOWN_TYPES:
        return WatchKind.UNKNOWN_TYPE, Severity.HIGH
    own = own_address.lower()
    if record.delta_type in {"internalTransfer", "spotTransfer"}:
        return _directed(
            record,
            own,
            out_kind=(
                WatchKind.TRANSFER_OUT
                if record.delta_type == "internalTransfer"
                else WatchKind.SPOT_TRANSFER_OUT
            ),
            in_kind=(
                WatchKind.TRANSFER_IN
                if record.delta_type == "internalTransfer"
                else WatchKind.SPOT_TRANSFER_IN
            ),
            out_severity=Severity.HIGH,
        )
    if record.delta_type == "subAccountTransfer":
        return _directed(
            record,
            own,
            out_kind=WatchKind.SUB_ACCOUNT_OUT,
            in_kind=WatchKind.SUB_ACCOUNT_IN,
            out_severity=Severity.MEDIUM,
        )
    if record.delta_type == "withdraw":
        return WatchKind.WITHDRAWAL, Severity.HIGH
    if record.delta_type == "deposit":
        return WatchKind.DEPOSIT, Severity.LOW
    if record.delta_type in {"vaultCreate", "vaultDeposit"}:
        return WatchKind.VAULT_DEPOSIT, Severity.HIGH
    if record.delta_type == "vaultWithdraw":
        return WatchKind.VAULT_WITHDRAW, Severity.MEDIUM
    if record.delta_type in {"vaultDistribution", "vaultLeaderCommission"}:
        return WatchKind.VAULT_OTHER, Severity.LOW
    if record.delta_type == "liquidation":
        return WatchKind.LIQUIDATION, Severity.MEDIUM
    if record.delta_type in _BOOKKEEPING:
        return WatchKind.BOOKKEEPING, Severity.LOW
    return WatchKind.UNKNOWN_TYPE, Severity.HIGH


def _directed(
    record: LedgerRecord,
    own: str,
    *,
    out_kind: WatchKind,
    in_kind: WatchKind,
    out_severity: Severity,
) -> tuple[WatchKind, Severity]:
    user = record.user
    destination = record.destination
    if user is None or destination is None:
        return WatchKind.TRANSFER_UNCLEAR, Severity.HIGH
    if user == own and destination != own:
        return out_kind, out_severity
    if destination == own and user != own:
        return in_kind, Severity.LOW
    return WatchKind.TRANSFER_UNCLEAR, Severity.HIGH
