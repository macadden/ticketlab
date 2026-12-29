"""Anti-bot checks that run before a reservation (docs/spec/12-bot-defense.md; 10-design.md).

ReserveTickets runs them in order; iteration 2 adds more without changing it.
"""

import uuid
from typing import Protocol

from app.domain.audit import ResourceType
from app.domain.errors import ReservationCooldown
from app.domain.users import User
from app.ports.abandonment import AbandonmentCounter


class ReservationGuard(Protocol):
    async def check(self, buyer: User, event_id: uuid.UUID) -> None:
        """Raise the refusal, or return to let the reservation continue."""
        ...


class AbandonmentGuard:
    """Two abandoned reservations in an event pause reserving there (S-23).

    Fails closed: with Redis down the penalty is unknown and nothing is reserved (S-27).
    """

    def __init__(self, abandonments: AbandonmentCounter) -> None:
        self._abandonments = abandonments

    async def check(self, buyer: User, event_id: uuid.UUID) -> None:
        remaining_s = await self._abandonments.cooldown_s(event_id, buyer.identity_hash)
        if remaining_s > 0:
            raise ReservationCooldown(
                remaining_s,
                log_context={
                    "resource_type": ResourceType.EVENT.value,
                    "resource_id": str(event_id),
                },
            )
