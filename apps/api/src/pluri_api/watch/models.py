"""Watcher events. An event never carries an address, amount, hash, or raw delta."""

from __future__ import annotations

import hashlib
from enum import StrEnum

from pydantic import field_validator

from pluri_api.domain.models import DomainModel, Text


class Severity(StrEnum):
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"


class WatchKind(StrEnum):
    TRANSFER_OUT = "TRANSFER_OUT"
    TRANSFER_IN = "TRANSFER_IN"
    TRANSFER_UNCLEAR = "TRANSFER_UNCLEAR"
    WITHDRAWAL = "WITHDRAWAL"
    DEPOSIT = "DEPOSIT"
    VAULT_DEPOSIT = "VAULT_DEPOSIT"
    VAULT_WITHDRAW = "VAULT_WITHDRAW"
    VAULT_OTHER = "VAULT_OTHER"
    SUB_ACCOUNT_OUT = "SUB_ACCOUNT_OUT"
    SUB_ACCOUNT_IN = "SUB_ACCOUNT_IN"
    SPOT_TRANSFER_OUT = "SPOT_TRANSFER_OUT"
    SPOT_TRANSFER_IN = "SPOT_TRANSFER_IN"
    LIQUIDATION = "LIQUIDATION"
    BOOKKEEPING = "BOOKKEEPING"
    UNKNOWN_TYPE = "UNKNOWN_TYPE"
    UNPARSEABLE = "UNPARSEABLE"
    PAGING_STUCK = "PAGING_STUCK"
    PAGING_LIMIT = "PAGING_LIMIT"
    PAGE_FULL = "PAGE_FULL"
    AGENT_ADDED = "AGENT_ADDED"
    OUR_AGENT_MISSING = "OUR_AGENT_MISSING"
    STAKING_DELEGATED_UP = "STAKING_DELEGATED_UP"
    STAKING_WITHDRAWAL_PENDING = "STAKING_WITHDRAWAL_PENDING"
    VAULT_POSITION_NEW = "VAULT_POSITION_NEW"
    STATE_UNPARSEABLE = "STATE_UNPARSEABLE"
    WATCH_BLIND = "WATCH_BLIND"


class PollStatus(StrEnum):
    OK = "OK"
    READ_FAILED = "READ_FAILED"
    SINK_FAILED = "SINK_FAILED"


class WatchAccount(DomainModel):
    account_ref: Text
    exchange_code: Text
    address: Text


class WatchEvent(DomainModel):
    """One alert. event_key is a digest. No address, amount, hash, or raw delta."""

    account_ref: Text
    kind: WatchKind
    severity: Severity
    time_ms: int
    event_key: Text

    @field_validator("time_ms", mode="before")
    @classmethod
    def time_is_plain_int(cls, value: object) -> object:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("time_ms must be a whole number")
        return value


class PollResult(DomainModel):
    status: PollStatus
    events_emitted: tuple[WatchEvent, ...]


def watcher_event_key(kind: WatchKind, time_ms: int) -> str:
    material = f"{kind.value}\n{time_ms}\n{kind.value}".encode()
    return hashlib.sha256(material).hexdigest()
