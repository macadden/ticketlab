"""Repositories and the unit of work (docs/spec/10-design.md, "Use cases").

`Transactions` opens one transaction per use case: it commits when the block ends and rolls back on
any exception. Implementations translate driver errors into DependencyUnavailable or
TransactionAborted and, once COMMIT was sent, CommitOutcomeUnknown (15-errors.md, principle 6).
A transaction that writes is opened through app/services/changes.py, which records its audit event
once the outcome of the COMMIT is known, or known to be unknown.
"""

import uuid
from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from typing import Protocol

from app.domain.events import Event, TicketType
from app.domain.outbox import DomainEvent
from app.domain.reservations import Reservation
from app.domain.users import User


class UserRepository(Protocol):
    async def by_subject(self, issuer: str, subject: str) -> User | None: ...

    async def add_if_absent(self, user: User, issuer: str, subject: str) -> bool:
        """Insert unless any unique constraint already holds a row; True when it was inserted."""
        ...

    async def link_door_staff(self, user: User) -> None:
        """Fill staff_id on the pending door assignments of the user's email (F0 step 5)."""
        ...

    async def identity_hash(self, user_id: uuid.UUID) -> str:
        """Of an existing user; it never changes (S-22)."""
        ...


class EventRepository(Protocol):
    async def add(self, event: Event) -> None: ...

    async def get(self, event_id: uuid.UUID) -> Event | None: ...

    async def get_for_update(self, event_id: uuid.UUID) -> Event | None:
        """Lock the event row: edits, ticket type changes and publishing are serialised (S-11)."""
        ...

    async def save(self, event: Event) -> None:
        """Write the editable fields, status and version of an event read with get_for_update."""
        ...

    async def of_organizer(
        self, organizer_id: uuid.UUID, *, limit: int, offset: int
    ) -> tuple[Sequence[Event], int]:
        """One page, newest first, and the total."""
        ...

    async def ticket_types(self, event_id: uuid.UUID) -> Sequence[TicketType]: ...

    async def add_ticket_type(self, ticket_type: TicketType) -> None: ...

    async def delete_ticket_type(self, event_id: uuid.UUID, ticket_type_id: uuid.UUID) -> bool: ...

    async def hold_units(
        self, event_id: uuid.UUID, ticket_type_id: uuid.UUID, quantity: int
    ) -> int | None:
        """Add to `held` if the capacity allows it; the price in cents, or None when it does not.

        Locks the row: callers go through ticket types in ticket_type_id order (05-async.md).
        """
        ...

    async def release_units(self, ticket_type_id: uuid.UUID, quantity: int) -> None:
        """Take from `held`; same lock order."""
        ...

    async def open_ticket_type_ids(self, now: datetime) -> Sequence[uuid.UUID]:
        """Ticket types of the published events that have not started, in id order."""
        ...

    async def available_units(self, ticket_type_id: uuid.UUID) -> int | None:
        """capacity - sold - held as committed now, without a lock; None when it is gone."""
        ...


class ReservationRepository(Protocol):
    async def lock_identity(self, event_id: uuid.UUID, identity_hash: str) -> None:
        """Serialise the reservations of one identity for one event until the transaction ends.

        Taken before any row lock; rows committed meanwhile are visible to the next statement.
        """
        ...

    async def by_key(self, buyer_id: uuid.UUID, idempotency_key: str) -> Reservation | None: ...

    async def lock_active(self, buyer_id: uuid.UUID, event_id: uuid.UUID) -> bool:
        """Lock the buyer's HELD reservation of the event; False when there is none."""
        ...

    async def units_of_identity(self, event_id: uuid.UUID, identity_hash: str) -> int:
        """Units HELD or CONFIRMED by every account of the identity (S-22)."""
        ...

    async def add(self, reservation: Reservation) -> None:
        """Raises ReservationAlreadyActive, or IdempotencyKeyReused if another event has the key."""
        ...

    async def get(self, reservation_id: uuid.UUID) -> Reservation | None: ...

    async def get_for_update(self, reservation_id: uuid.UUID) -> Reservation | None: ...

    async def save_status(self, reservation: Reservation) -> None: ...

    async def overdue_ids(self, before: datetime, *, limit: int) -> Sequence[uuid.UUID]:
        """HELD reservations whose `expires_at` is earlier than `before`, oldest first, no locks."""
        ...


class Outbox(Protocol):
    async def add(self, event: DomainEvent) -> None: ...


class UnitOfWork(Protocol):
    @property
    def users(self) -> UserRepository: ...

    @property
    def events(self) -> EventRepository: ...

    @property
    def reservations(self) -> ReservationRepository: ...

    @property
    def outbox(self) -> Outbox: ...


class Transactions(Protocol):
    def __call__(self) -> AbstractAsyncContextManager[UnitOfWork]: ...
