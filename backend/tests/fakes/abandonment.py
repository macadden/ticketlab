"""InMemoryAbandonmentCounter; `available = False` breaks Redis."""

import math
import time
import uuid

from app.domain.reservations import ABANDONMENT_PENALTY, ABANDONMENTS_TO_BLOCK
from app.ports.errors import DependencyUnavailable


class InMemoryAbandonmentCounter:
    def __init__(self) -> None:
        self.counts: dict[tuple[uuid.UUID, str], tuple[int, float]] = {}
        self.available = True

    def _live(self, key: tuple[uuid.UUID, str]) -> tuple[int, float]:
        if not self.available:
            raise DependencyUnavailable(log_context={"dependency": "redis"})
        count, ends_at = self.counts.get(key, (0, 0.0))
        remaining = ends_at - time.monotonic()
        return (count, remaining) if remaining > 0 else (0, 0.0)

    async def record(self, event_id: uuid.UUID, identity_hash: str) -> None:
        key = (event_id, identity_hash)
        count, _ = self._live(key)
        self.counts[key] = (count + 1, time.monotonic() + ABANDONMENT_PENALTY.total_seconds())

    async def cooldown_s(self, event_id: uuid.UUID, identity_hash: str) -> int:
        count, remaining = self._live((event_id, identity_hash))
        return math.ceil(remaining) if count >= ABANDONMENTS_TO_BLOCK else 0
