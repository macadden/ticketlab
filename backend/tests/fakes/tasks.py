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
        self._dispatch("expire_reservation", reservation_id, max(delay, timedelta(0)))

    async def process_payment(self, payment_id: uuid.UUID) -> None:
        self._dispatch("process_payment", payment_id, timedelta(0))

    def _dispatch(self, task: str, argument: uuid.UUID, delay: timedelta) -> None:
        if not self.available:
            raise DependencyUnavailable(log_context={"dependency": "rabbitmq"})
        self.dispatched.append(Dispatched(task, (argument,), delay))
