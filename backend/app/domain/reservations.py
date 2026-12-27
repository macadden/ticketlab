"""Reservation lifecycle as a transitions table (docs/spec/03-domain.md, 10-design.md)."""

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from app.domain.errors import InvalidReservationTransition

HOLD_DURATION = timedelta(minutes=10)
MAX_UNITS_PER_RESERVATION = 6


class ReservationStatus(StrEnum):
    HELD = "HELD"
    CONFIRMED = "CONFIRMED"
    EXPIRED = "EXPIRED"
    CANCELLED = "CANCELLED"


_TRANSITIONS: dict[ReservationStatus, frozenset[ReservationStatus]] = {
    ReservationStatus.HELD: frozenset(
        {ReservationStatus.CONFIRMED, ReservationStatus.EXPIRED, ReservationStatus.CANCELLED}
    ),
    ReservationStatus.CONFIRMED: frozenset(),
    ReservationStatus.EXPIRED: frozenset(),
    ReservationStatus.CANCELLED: frozenset(),
}


def hold_expiry(created_at: datetime, event_starts_at: datetime) -> datetime:
    """10 minutes, or until the event starts if that is sooner (business rule 1)."""
    return min(created_at + HOLD_DURATION, event_starts_at)


@dataclass(frozen=True, slots=True)
class ReservationItem:
    ticket_type_id: uuid.UUID
    quantity: int
    unit_price_cents: int


@dataclass(slots=True)
class Reservation:
    id: uuid.UUID
    buyer_id: uuid.UUID
    event_id: uuid.UUID
    expires_at: datetime
    items: tuple[ReservationItem, ...]
    status: ReservationStatus = ReservationStatus.HELD

    @property
    def total_cents(self) -> int:
        return sum(item.quantity * item.unit_price_cents for item in self.items)

    def is_overdue(self, now: datetime) -> bool:
        """Still HELD past its deadline: the expiry task has not run yet."""
        return self.status is ReservationStatus.HELD and now >= self.expires_at

    def confirm(self) -> None:
        self._move_to(ReservationStatus.CONFIRMED)

    def expire(self) -> None:
        self._move_to(ReservationStatus.EXPIRED)

    def cancel(self) -> None:
        self._move_to(ReservationStatus.CANCELLED)

    def _move_to(self, target: ReservationStatus) -> None:
        if target not in _TRANSITIONS[self.status]:
            raise InvalidReservationTransition(
                log_context={"resource_type": "reservation", "resource_id": str(self.id)}
            )
        self.status = target
