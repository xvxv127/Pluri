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
    CANCEL = "CANCEL"
    CANCEL_ALL = "CANCEL_ALL"
    SET_LEVERAGE = "SET_LEVERAGE"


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


class CancelOutcome(StrEnum):
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"
    UNKNOWN = "UNKNOWN"
    NOT_SENT = "NOT_SENT"


class TpSlStyle(StrEnum):
    NONE = "NONE"
    ATTACHED_TO_ORDER = "ATTACHED_TO_ORDER"
    SEPARATE_TRIGGER_ORDERS = "SEPARATE_TRIGGER_ORDERS"


class MarketOrderStyle(StrEnum):
    NATIVE_MARKET = "NATIVE_MARKET"
    IOC_LIMIT_WITH_SLIPPAGE = "IOC_LIMIT_WITH_SLIPPAGE"


class RateLimitScope(StrEnum):
    IP = "IP"
    ACCOUNT = "ACCOUNT"
    API_KEY = "API_KEY"


class ExchangeEnvironment(StrEnum):
    LIVE = "LIVE"
    TESTNET = "TESTNET"


class CredentialStyle(StrEnum):
    API_KEY_SECRET = "API_KEY_SECRET"
    AGENT_WALLET = "AGENT_WALLET"
    OAUTH = "OAUTH"
    OTHER = "OTHER"


class ConnectionEventKind(StrEnum):
    CONNECTED = "CONNECTED"
    DISCONNECTED = "DISCONNECTED"
    RECONNECTED_WITH_GAP = "RECONNECTED_WITH_GAP"
    AUTH_FAILED = "AUTH_FAILED"
    AGENT_EXPIRED = "AGENT_EXPIRED"
