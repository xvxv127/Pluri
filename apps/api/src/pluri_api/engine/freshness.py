from decimal import Decimal

from pluri_api.engine.enums import LegStatus
from pluri_api.engine.models import Leg


def is_fresh_leg(leg: Leg) -> bool:
    """True only for a brand-new PENDING leg that has never been stored."""
    return (
        leg.status is LegStatus.PENDING
        and leg.attempts == ()
        and leg.filled_quantity == Decimal("0")
        and leg.version == 0
        and leg.last_sequence == 0
    )
