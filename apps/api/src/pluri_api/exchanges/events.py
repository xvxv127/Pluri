from datetime import datetime
from typing import Annotated

from pydantic import AfterValidator

from pluri_api.domain.enums import ConnectionEventKind
from pluri_api.domain.models import (
    Balance,
    DomainModel,
    ExchangeOrder,
    Fill,
    Position,
    Text,
    _utc_timestamp,
)

UtcTimestamp = Annotated[datetime, AfterValidator(_utc_timestamp)]


class OrderUpdate(DomainModel):
    """An order snapshot the venue reported at one UTC time."""

    order: ExchangeOrder
    timestamp: UtcTimestamp


class FillEvent(DomainModel):
    """A fill the venue reported. The wrapped fill carries its own trade time."""

    fill: Fill
    timestamp: UtcTimestamp


class PositionUpdate(DomainModel):
    """A position snapshot the venue reported."""

    position: Position


class BalanceUpdate(DomainModel):
    """A balance snapshot the venue reported."""

    balance: Balance


class ConnectionEvent(DomainModel):
    """A private-stream connection change. The message must not contain a secret."""

    kind: ConnectionEventKind
    message: Text


AccountEvent = OrderUpdate | FillEvent | PositionUpdate | BalanceUpdate | ConnectionEvent
