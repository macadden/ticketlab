"""InMemoryStockCounter; `available = False` breaks Redis."""

import uuid
from collections.abc import Mapping

from app.ports.errors import DependencyUnavailable
from app.ports.stock import StockReply


class InMemoryStockCounter:
    def __init__(self) -> None:
        self.units: dict[uuid.UUID, int] = {}
        self.available = True

    def _ensure_available(self) -> None:
        if not self.available:
            raise DependencyUnavailable(log_context={"dependency": "redis"})

    async def initialise(self, available: Mapping[uuid.UUID, int]) -> None:
        self._ensure_available()
        self.units = {**available, **self.units}

    async def reserve(self, units: Mapping[uuid.UUID, int]) -> StockReply:
        self._ensure_available()
        for ticket_type_id, quantity in units.items():
            if ticket_type_id not in self.units:
                return StockReply.COLD
            if self.units[ticket_type_id] < quantity:
                return StockReply.SHORT
        for ticket_type_id, quantity in units.items():
            self.units[ticket_type_id] -= quantity
        return StockReply.RESERVED

    async def release(self, units: Mapping[uuid.UUID, int]) -> None:
        self._ensure_available()
        for ticket_type_id, quantity in units.items():
            if ticket_type_id in self.units:
                self.units[ticket_type_id] += quantity
