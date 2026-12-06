import hashlib
from uuid import UUID


def derive_client_order_id(request_id: UUID, leg_id: UUID, attempt: int = 0) -> str:
    """Stable 32-character id. Adapters add any venue-specific formatting later."""
    if not isinstance(request_id, UUID) or not isinstance(leg_id, UUID):
        raise TypeError("request_id and leg_id must be UUIDs")
    if isinstance(attempt, bool) or not isinstance(attempt, int):
        raise TypeError("attempt must be a whole number")
    if attempt < 0:
        raise ValueError("attempt must not be negative")
    payload = f"{request_id.hex}:{leg_id.hex}:{attempt}".encode()
    return hashlib.sha256(payload).hexdigest()[:32]
