"""InMemoryStockCounter; `available = False` breaks Redis."""

import time
import uuid
from collections.abc import Mapping
from datetime import timedelta

from app.domain.ids import new_id
from app.ports.errors import DependencyUnavailable
from app.ports.stock import StockReply


class InMemoryStockCounter:
    def __init__(self, *, drift_min_age: timedelta = timedelta(seconds=60)) -> None:
        self.units: dict[uuid.UUID, int] = {}
        self.markers: dict[uuid.UUID, str] = {}
        self.readings: dict[uuid.UUID, tuple[int, float]] = {}
        self.lock: str | None = None
        self._min_age_s = drift_min_age.total_seconds()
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
            self.markers[ticket_type_id] = str(new_id())
            if ticket_type_id in self.units:
                self.units[ticket_type_id] += quantity

    async def marker(self, ticket_type_id: uuid.UUID) -> str:
        self._ensure_available()
        return self.markers.setdefault(ticket_type_id, str(new_id()))

    async def correct(self, ticket_type_id: uuid.UUID, *, available: int, marker: str) -> int:
        self._ensure_available()
        if ticket_type_id not in self.units:
            return 0
        gap = available - self.units[ticket_type_id]
        if gap <= 0:
            if self.markers.get(ticket_type_id) != marker:
                return 0
            self.readings.pop(ticket_type_id, None)
            self.units[ticket_type_id] += gap
            return gap
        seen, at = self.readings.get(ticket_type_id, (0, 0.0))
        if seen and time.monotonic() - at < self._min_age_s:
            return 0
        fix = min(gap, seen)
        self.units[ticket_type_id] += fix
        self.readings.pop(ticket_type_id, None)
        if gap > fix:
            self.readings[ticket_type_id] = (gap - fix, time.monotonic())
        return fix

    async def lock_reconcile(self) -> str | None:
        self._ensure_available()
        if self.lock is not None:
            return None
        self.lock = str(new_id())
        return self.lock

    async def unlock_reconcile(self, token: str) -> None:
        self._ensure_available()
        if self.lock == token:
            self.lock = None
