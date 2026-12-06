"""SIMULATED TEST DOUBLE. THIS IS NOT A REAL EXCHANGE.

EVERY BALANCE, PRICE, ORDER, FILL AND POSITION IT RETURNS IS SIMULATED AND
MUST NEVER BE PRESENTED AS REAL MARKET DATA.

NOT SIMULATED
- no order book depth (market orders fill any size at the best bid or ask)
- no liquidation
- no funding payments (get_funding_payments returns an empty list)
- unrealized PnL is not included in available margin
- fees do not reduce available margin before they are charged
- prices never move unless set_price is called
"""

from pluri_api.config import Settings
from pluri_api.exchanges.fake.adapter import FakeExchangeAdapter, default_instruments
from pluri_api.exchanges.fake.faults import Fault, FaultKind, FaultPlan
from pluri_api.exchanges.registry import register_adapter

__all__ = [
    "FakeExchangeAdapter",
    "Fault",
    "FaultKind",
    "FaultPlan",
    "build_fake_exchange",
    "default_instruments",
    "register_fake_for_development",
]


def build_fake_exchange(
    allow_fake: bool,
    settings: Settings | None = None,
    **options: object,
) -> FakeExchangeAdapter:
    """Create the fake adapter. Refused when ENVIRONMENT is production."""
    current = settings if settings is not None else Settings()
    if current.environment == "production":
        raise RuntimeError("fake exchange cannot be created when ENVIRONMENT is production")
    return FakeExchangeAdapter(allow_fake=allow_fake, **options)  # type: ignore[arg-type]


def register_fake_for_development(settings: Settings | None = None, **options: object) -> None:
    """Register exchange code 'fake'. Not called on import. Refused in production."""
    current = settings if settings is not None else Settings()
    if current.environment == "production":
        raise RuntimeError("fake exchange cannot be registered when ENVIRONMENT is production")

    def factory() -> FakeExchangeAdapter:
        return build_fake_exchange(allow_fake=True, settings=current, **options)

    register_adapter("fake", factory)
