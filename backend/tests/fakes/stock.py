"""InMemoryStockCounter; `available = False` breaks Redis."""

import uuid
from collections.abc import Mapping

from app.ports.errors import DependencyUnavailable


class InMemoryStockCounter:
    def __init__(self) -> None:
        self.units: dict[uuid.UUID, int] = {}
        self.available = True

    async def initialise(self, available: Mapping[uuid.UUID, int]) -> None:
        if not self.available:
            raise DependencyUnavailable(log_context={"dependency": "redis"})
        self.units = {**available, **self.units}
