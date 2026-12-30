"""Reservation lifecycle as a transitions table (docs/spec/03-domain.md, 10-design.md)."""

import hashlib
import json
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from app.domain.audit import Operation
from app.domain.errors import (
    InvalidReservationTransition,
    ReservationExpired,
    TicketLimitExceeded,
)

HOLD_DURATION = timedelta(minutes=10)
MAX_UNITS_PER_RESERVATION = 6
# Business rule 13 (S-23): expired or cancelled holds of one identity in one event.
ABANDONMENTS_TO_BLOCK = 2
ABANDONMENT_PENALTY = timedelta(minutes=30)
MAX_UNITS_PER_IDENTITY = 6  # per event, HELD plus CONFIRMED (business rules 2 and 11)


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
class ReservationLine:
    """What the buyer asks for: units of one ticket type."""

    ticket_type_id: uuid.UUID
    quantity: int


def in_lock_order(lines: Iterable[ReservationLine]) -> tuple[ReservationLine, ...]:
    """Sorted by ticket_type_id: no two reservations lock rows in opposite order (05-async.md)."""
    return tuple(sorted(lines, key=lambda line: line.ticket_type_id))


def request_fingerprint(event_id: uuid.UUID, lines: Iterable[ReservationLine]) -> str:
    """Hex SHA-256 of the canonical request (03-domain.md); the order of the items is irrelevant."""
    items = [[str(line.ticket_type_id), line.quantity] for line in in_lock_order(lines)]
    canonical = json.dumps({"event_id": str(event_id), "items": items}, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def ensure_within_limit(event_id: uuid.UUID, already: int, requested: int) -> None:
    """At most 6 units per identity and event. `already` is read under the advisory lock (S-05)."""
    if already + requested > MAX_UNITS_PER_IDENTITY:
        raise TicketLimitExceeded(
            log_context={"resource_type": "event", "resource_id": str(event_id)}
        )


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
    created_at: datetime
    expires_at: datetime
    items: tuple[ReservationItem, ...]
    # Never returned by the API and never logged (03-domain.md, S-26).
    idempotency_key: str
    idempotency_fingerprint: str
    status: ReservationStatus = ReservationStatus.HELD

    @property
    def total_cents(self) -> int:
        return sum(item.quantity * item.unit_price_cents for item in self.items)

    @property
    def units(self) -> int:
        return sum(item.quantity for item in self.items)

    def is_overdue(self, now: datetime) -> bool:
        """Still HELD past its deadline: the expiry task has not run yet."""
        return self.status is ReservationStatus.HELD and now >= self.expires_at

    def ensure_payable(self, now: datetime) -> None:
        """A checkout needs a hold that is still running (F2 step 1)."""
        refusal = self._refusal(Operation.PAYMENT_CHECKOUT)
        if self.status is not ReservationStatus.HELD:
            raise InvalidReservationTransition(log_context=refusal)
        if self.is_overdue(now):
            raise ReservationExpired(log_context=refusal)

    def confirm(self) -> None:
        self._move_to(ReservationStatus.CONFIRMED)

    def expire(self) -> None:
        self._move_to(ReservationStatus.EXPIRED)

    def cancel(self) -> None:
        """Allowed while HELD, even past its deadline (F1, "Ending a hold")."""
        self._move_to(ReservationStatus.CANCELLED, action=Operation.RESERVATION_CANCEL)

    def _move_to(
        self, target: ReservationStatus, *, action: Operation = Operation.RESERVATION_CREATE
    ) -> None:
        if target not in _TRANSITIONS[self.status]:
            raise InvalidReservationTransition(log_context=self._refusal(action))
        self.status = target

    def _refusal(self, action: Operation) -> dict[str, str | int]:
        return {
            "resource_type": "reservation",
            "resource_id": str(self.id),
            "action": action.value,
        }
