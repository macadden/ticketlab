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
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from app.domain.events import Event, TicketType
from app.domain.outbox import DomainEvent
from app.domain.payments import Payment, PaymentResult
from app.domain.reservations import Reservation
from app.domain.tickets import Ticket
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

    async def sell_units(self, ticket_type_id: uuid.UUID, quantity: int) -> None:
        """Move units from `held` to `sold` in one statement; same lock order.

        The caller's reservation holds them, so fewer held units than that is a bug: RuntimeError.
        """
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


@dataclass(frozen=True, slots=True)
class DecidedPayment:
    payment_id: uuid.UUID
    decision: PaymentResult


@dataclass(frozen=True, slots=True)
class UnappliedDecision:
    """What process_payment needs before its first lock. Neither value ever changes."""

    event_id: uuid.UUID
    decision: PaymentResult


class PaymentRepository(Protocol):
    async def pending_of(self, reservation_id: uuid.UUID) -> Payment | None:
        """The PENDING payment of a reservation, without a lock: it never waits for the payment row.

        There is at most one. It may already have a stored decision that nobody has applied yet.
        """
        ...

    async def add(self, payment: Payment) -> None:
        """The caller holds the reservation row, so no other PENDING payment can appear."""
        ...

    async def store_decision(
        self, decision: PaymentResult, *, decided_at: datetime, recover_at: datetime
    ) -> uuid.UUID | None:
        """Write the first decision of a PENDING payment, all of it in one statement (ADR 0019).

        The payment's id, or None when there is nothing to write: no such payment, or it already
        has a decision. Locks the payment row and no other.
        """
        ...

    async def by_provider_ref(self, provider_ref: uuid.UUID) -> DecidedPayment | None:
        """The payment and its stored decision, without a lock; None when there is no payment.

        Only after store_decision found nothing to write: a payment without a decision is a bug.
        """
        ...

    async def unapplied(self, payment_id: uuid.UUID) -> UnappliedDecision | None:
        """Without a lock; None unless the payment is PENDING and has a stored decision."""
        ...

    async def lock_card(self, event_id: uuid.UUID, payment_fingerprint: str) -> None:
        """Serialise the payments of one card for one event until the transaction ends (S-22).

        Taken before any row lock; rows committed meanwhile are visible to the next statement.
        """
        ...

    async def get_for_update(self, payment_id: uuid.UUID) -> Payment | None: ...

    async def units_of_card(self, event_id: uuid.UUID, payment_fingerprint: str) -> int:
        """Units of the event's CONFIRMED reservations paid with this card. Under lock_card."""
        ...

    async def save_outcome(self, payment: Payment) -> None:
        """Write the status and the refund reason, together."""
        ...

    async def due_ids(self, now: datetime, *, limit: int) -> Sequence[uuid.UUID]:
        """PENDING payments with a stored decision and due for recovery, oldest first, no locks."""
        ...

    async def move_back(self, payment_id: uuid.UUID, *, now: datetime) -> None:
        """Wait longer before the next recovery, if the payment is still unapplied (ADR 0019)."""
        ...


class TicketRepository(Protocol):
    async def add_all(self, tickets: Sequence[Ticket]) -> None: ...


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
    def payments(self) -> PaymentRepository: ...

    @property
    def tickets(self) -> TicketRepository: ...

    @property
    def outbox(self) -> Outbox: ...


class Transactions(Protocol):
    def __call__(self) -> AbstractAsyncContextManager[UnitOfWork]: ...
