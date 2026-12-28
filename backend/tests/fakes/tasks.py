"""InMemoryTaskDispatcher: records what would be enqueued; `available = False` breaks the broker."""

import uuid
from dataclasses import dataclass
from datetime import timedelta

from app.ports.errors import DependencyUnavailable


@dataclass(frozen=True)
class Dispatched:
    task: str
    args: tuple[uuid.UUID, ...]
    delay: timedelta


class InMemoryTaskDispatcher:
    def __init__(self) -> None:
        self.dispatched: list[Dispatched] = []
        self.available = True

    async def expire_reservation(self, reservation_id: uuid.UUID, *, delay: timedelta) -> None:
        if not self.available:
            raise DependencyUnavailable(log_context={"dependency": "rabbitmq"})
        delay = max(delay, timedelta(0))
        self.dispatched.append(Dispatched("expire_reservation", (reservation_id,), delay))
