"""AbandonmentCounter port: reservations given up per identity and event (S-23)."""

import uuid
from typing import Protocol


class AbandonmentCounter(Protocol):
    """Raises DependencyUnavailable. For record() that is an unknown outcome, so it is never
    repeated: a second call could count twice."""

    async def record(self, event_id: uuid.UUID, identity_hash: str) -> None:
        """Count one expired or cancelled reservation and restart the 30-minute penalty window."""
        ...

    async def cooldown_s(self, event_id: uuid.UUID, identity_hash: str) -> int:
        """Whole seconds, rounded up, until the identity may reserve again; 0 when it may now."""
        ...
