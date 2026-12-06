from enum import StrEnum


class PositionSide(StrEnum):
    LONG = "LONG"
    SHORT = "SHORT"


class OrderSide(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class OrderType(StrEnum):
    MARKET = "MARKET"
    LIMIT = "LIMIT"


class TimeInForce(StrEnum):
    GTC = "GTC"
    IOC = "IOC"
    ALO = "ALO"


class MarginMode(StrEnum):
    CROSS = "CROSS"
    ISOLATED = "ISOLATED"


class PositionMode(StrEnum):
    ONE_WAY = "ONE_WAY"
    HEDGE = "HEDGE"


class AccountStatus(StrEnum):
    CONNECTING = "CONNECTING"
    ACTIVE = "ACTIVE"
    DEGRADED = "DEGRADED"
    AUTH_FAILED = "AUTH_FAILED"
    AGENT_EXPIRED = "AGENT_EXPIRED"
    DISCONNECTED = "DISCONNECTED"


class RequestType(StrEnum):
    OPEN = "OPEN"
    CLOSE = "CLOSE"


class LegPolicy(StrEnum):
    LEAVE_FILLED = "LEAVE_FILLED"
    UNWIND_ON_FAILURE = "UNWIND_ON_FAILURE"


class OrderStatus(StrEnum):
    OPEN = "OPEN"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    UNKNOWN = "UNKNOWN"
