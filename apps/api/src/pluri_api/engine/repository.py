from typing import Protocol
from uuid import UUID

from pluri_api.domain.enums import RequestType
from pluri_api.domain.errors import TradingError
from pluri_api.engine.models import Action, EngineEvent, Leg
from pluri_api.engine.records import ActionRecord, EventRecord


class RequestIdConflict(TradingError):
    """The same user reused a request_id with a different fingerprint."""

    code = "request_id_conflict"


class EventConflict(TradingError):
    """The same leg sequence was reused with a different event payload."""

    code = "event_conflict"


class NotFound(TradingError):
    """The action or leg is missing, or it belongs to another user."""

    code = "not_found"


class EngineRepository(Protocol):
    """Storage boundary for engine actions, legs and events.

    Every call takes now_ms from the caller. The repository never reads a clock
    and never edits a leg except by calling the machine.
    """

    async def create_action(
        self,
        user_id: str,
        action: Action,
        kind: RequestType,
        request_fingerprint: str,
        now_ms: int,
    ) -> tuple[ActionRecord, Action, bool]:
        """Store the action and every leg, or store nothing.

        The same user, request_id and fingerprint returns the existing action
        with created=False. A different fingerprint raises RequestIdConflict.
        """

    async def get_action(self, user_id: str, request_id: UUID) -> tuple[ActionRecord, Action]:
        """Return the action for this user. Another user's request_id is NotFound."""

    async def get_leg(self, leg_id: UUID) -> Leg:
        """Return the stored leg, or NotFound."""

    async def list_events(self, leg_id: UUID) -> list[EventRecord]:
        """Return committed events for the leg, ordered by sequence."""

    async def apply_event(self, leg_id: UUID, event: EngineEvent, now_ms: int) -> Leg:
        """Apply one event through the machine and commit the leg and event together.

        Returns only after the commit. An early LookupNotFound stores no event.
        """

    async def list_open_attempts_for_recovery(self) -> list[Leg]:
        """Recovery only. Legs whose last attempt is SENDING or UNCLEAR, all users."""
