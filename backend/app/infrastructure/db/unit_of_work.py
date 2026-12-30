"""SQLAlchemy unit of work and repositories (app/ports/persistence.py; 10-design.md).

One AsyncSession per request, one `session.begin()` block per use case. Rows are mapped to domain
entities explicitly; driver errors never leave this module (15-errors.md, principle 6).
"""

import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import datetime

import asyncpg  # type: ignore[import-untyped]
import sqlalchemy.exc
from sqlalchemy import Select, delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.errors import IdempotencyKeyReused, ReservationAlreadyActive, TicketLabError
from app.domain.events import Event, EventStatus, TicketType
from app.domain.ids import new_id
from app.domain.outbox import DomainEvent
from app.domain.payments import (
    RECOVER_AFTER,
    RECOVER_AT_MOST,
    RECOVER_MAX_EXPONENT,
    Payment,
    PaymentResult,
    PaymentStatus,
    RefundReason,
)
from app.domain.reservations import Reservation, ReservationItem, ReservationStatus
from app.domain.tickets import Ticket
from app.domain.users import User
from app.infrastructure.db.models import (
    EventRow,
    EventStaffRow,
    OutboxEventRow,
    PaymentRow,
    ReservationItemRow,
    ReservationRow,
    TicketRow,
    TicketTypeRow,
    UserRow,
)
from app.infrastructure.errors import (
    CommitOutcomeUnknown,
    DependencyUnavailable,
    TransactionAborted,
)
from app.ports.persistence import DecidedPayment, UnappliedDecision, UnitOfWork

# deadlock_detected and serialization_failure: nothing was committed.
_ABORTED = frozenset({"40P01", "40001"})
# Connection, resources, operator intervention (statement_timeout included) and system errors.
_UNAVAILABLE_CLASSES = ("08", "53", "57", "58")
# The same without 53: out of resources, PostgreSQL refused the COMMIT and stored nothing.
_UNKNOWN_COMMIT_CLASSES = ("08", "57", "58")


def _translate(
    exc: sqlalchemy.exc.DBAPIError, *, commit_sent: bool = False
) -> TicketLabError | None:
    sqlstate = getattr(exc.orig, "sqlstate", None)
    if sqlstate in _ABORTED:
        return TransactionAborted(log_context={"dependency": "postgres"})
    lost = isinstance(sqlstate, str) and sqlstate.startswith(_UNKNOWN_COMMIT_CLASSES)
    if commit_sent and (lost or exc.connection_invalidated):
        return CommitOutcomeUnknown(log_context={"dependency": "postgres"})
    unavailable = isinstance(sqlstate, str) and sqlstate.startswith(_UNAVAILABLE_CLASSES)
    if unavailable or exc.connection_invalidated:
        return DependencyUnavailable(log_context={"dependency": "postgres"})
    return None  # an unmapped integrity or data error is a bug: internal_error


class SqlUserRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def by_subject(self, issuer: str, subject: str) -> User | None:
        row = (
            await self._session.execute(
                select(UserRow.id, UserRow.email, UserRow.identity_hash).where(
                    UserRow.auth_issuer == issuer, UserRow.auth_subject == subject
                )
            )
        ).one_or_none()
        if row is None:
            return None
        return User(id=row.id, email=row.email, identity_hash=row.identity_hash)

    async def add_if_absent(self, user: User, issuer: str, subject: str) -> bool:
        # No conflict target: a clash on any of the three unique constraints inserts nothing and
        # leaves the transaction usable; the caller tells the cases apart with by_subject().
        inserted = await self._session.scalar(
            insert(UserRow)
            .values(
                id=user.id,
                auth_issuer=issuer,
                auth_subject=subject,
                email=user.email,
                identity_hash=user.identity_hash,
            )
            .on_conflict_do_nothing()
            .returning(UserRow.id)
        )
        return inserted is not None

    async def link_door_staff(self, user: User) -> None:
        await self._session.execute(
            update(EventStaffRow)
            .where(EventStaffRow.email_normalized == user.email, EventStaffRow.staff_id.is_(None))
            .values(staff_id=user.id)
        )

    async def identity_hash(self, user_id: uuid.UUID) -> str:
        found = await self._session.execute(
            select(UserRow.identity_hash).where(UserRow.id == user_id)
        )
        return found.scalar_one()


def _event(row: EventRow) -> Event:
    return Event(
        id=row.id,
        organizer_id=row.organizer_id,
        title=row.title,
        description=row.description,
        city=row.city,
        venue=row.venue,
        starts_at=row.starts_at,
        on_sale_at=row.on_sale_at,
        status=EventStatus(row.status),
        poster_key=row.poster_key,
        version=row.version,
    )


def _ticket_type(row: TicketTypeRow) -> TicketType:
    return TicketType(
        id=row.id,
        event_id=row.event_id,
        name=row.name,
        price_cents=row.price_cents,
        capacity=row.capacity,
        sold=row.sold,
        held=row.held,
    )


class SqlEventRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, event: Event) -> None:
        await self._session.execute(
            insert(EventRow).values(
                id=event.id,
                organizer_id=event.organizer_id,
                title=event.title,
                description=event.description,
                city=event.city,
                venue=event.venue,
                starts_at=event.starts_at,
                on_sale_at=event.on_sale_at,
                status=event.status.value,
                version=event.version,
            )
        )

    async def get(self, event_id: uuid.UUID) -> Event | None:
        row = await self._session.scalar(select(EventRow).where(EventRow.id == event_id))
        return None if row is None else _event(row)

    async def get_for_update(self, event_id: uuid.UUID) -> Event | None:
        row = await self._session.scalar(
            select(EventRow)
            .where(EventRow.id == event_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return None if row is None else _event(row)

    async def save(self, event: Event) -> None:
        await self._session.execute(
            update(EventRow)
            .where(EventRow.id == event.id)
            .values(
                title=event.title,
                description=event.description,
                city=event.city,
                venue=event.venue,
                starts_at=event.starts_at,
                on_sale_at=event.on_sale_at,
                status=event.status.value,
                version=event.version,
            )
            .execution_options(synchronize_session=False)
        )

    async def of_organizer(
        self, organizer_id: uuid.UUID, *, limit: int, offset: int
    ) -> tuple[Sequence[Event], int]:
        mine = EventRow.organizer_id == organizer_id
        total = await self._session.scalar(select(func.count()).select_from(EventRow).where(mine))
        # UUIDv7 ids sort by creation time.
        rows = await self._session.scalars(
            select(EventRow).where(mine).order_by(EventRow.id.desc()).limit(limit).offset(offset)
        )
        return [_event(row) for row in rows], total or 0

    async def ticket_types(self, event_id: uuid.UUID) -> Sequence[TicketType]:
        rows = await self._session.scalars(
            select(TicketTypeRow)
            .where(TicketTypeRow.event_id == event_id)
            .order_by(TicketTypeRow.id)
            .execution_options(populate_existing=True)
        )
        return [_ticket_type(row) for row in rows]

    async def add_ticket_type(self, ticket_type: TicketType) -> None:
        await self._session.execute(
            insert(TicketTypeRow).values(
                id=ticket_type.id,
                event_id=ticket_type.event_id,
                name=ticket_type.name,
                price_cents=ticket_type.price_cents,
                capacity=ticket_type.capacity,
            )
        )

    async def delete_ticket_type(self, event_id: uuid.UUID, ticket_type_id: uuid.UUID) -> bool:
        deleted = await self._session.scalar(
            delete(TicketTypeRow)
            .where(TicketTypeRow.id == ticket_type_id, TicketTypeRow.event_id == event_id)
            .returning(TicketTypeRow.id)
            .execution_options(synchronize_session=False)
        )
        return deleted is not None

    async def hold_units(
        self, event_id: uuid.UUID, ticket_type_id: uuid.UUID, quantity: int
    ) -> int | None:
        price_cents: int | None = await self._session.scalar(
            update(TicketTypeRow)
            .where(
                TicketTypeRow.id == ticket_type_id,
                TicketTypeRow.event_id == event_id,
                TicketTypeRow.sold + TicketTypeRow.held + quantity <= TicketTypeRow.capacity,
            )
            .values(held=TicketTypeRow.held + quantity)
            .returning(TicketTypeRow.price_cents)
            .execution_options(synchronize_session=False)
        )
        return price_cents

    async def release_units(self, ticket_type_id: uuid.UUID, quantity: int) -> None:
        # held >= 0 is a CHECK: releasing twice would fail, never go below zero.
        await self._session.execute(
            update(TicketTypeRow)
            .where(TicketTypeRow.id == ticket_type_id)
            .values(held=TicketTypeRow.held - quantity)
            .execution_options(synchronize_session=False)
        )

    async def sell_units(self, ticket_type_id: uuid.UUID, quantity: int) -> None:
        sold = await self._session.scalar(
            update(TicketTypeRow)
            .where(TicketTypeRow.id == ticket_type_id, TicketTypeRow.held >= quantity)
            .values(held=TicketTypeRow.held - quantity, sold=TicketTypeRow.sold + quantity)
            .returning(TicketTypeRow.id)
            .execution_options(synchronize_session=False)
        )
        if sold is None:
            raise RuntimeError(f"ticket type {ticket_type_id} does not hold {quantity} units")

    async def open_ticket_type_ids(self, now: datetime) -> Sequence[uuid.UUID]:
        ids = await self._session.scalars(
            select(TicketTypeRow.id)
            .join(EventRow, EventRow.id == TicketTypeRow.event_id)
            .where(EventRow.status == EventStatus.PUBLISHED.value, EventRow.starts_at > now)
            .order_by(TicketTypeRow.id)
        )
        return ids.all()

    async def available_units(self, ticket_type_id: uuid.UUID) -> int | None:
        available: int | None = await self._session.scalar(
            select(TicketTypeRow.capacity - TicketTypeRow.sold - TicketTypeRow.held).where(
                TicketTypeRow.id == ticket_type_id
            )
        )
        return available


# Unique constraints of reservations and the error each one means (15-errors.md, principle 6).
_RESERVATION_CONFLICTS: dict[str, type[TicketLabError]] = {
    "uq_reservations_buyer_event_held": ReservationAlreadyActive,
    # A duplicate for the same event waits on the advisory lock and then finds the stored key, so
    # only the same key sent for another event reaches this constraint.
    "uq_reservations_buyer_idempotency_key": IdempotencyKeyReused,
}


def _violated_constraint(exc: sqlalchemy.exc.IntegrityError) -> str | None:
    cause = getattr(exc.orig, "__cause__", None)
    name = getattr(cause, "constraint_name", None)
    return name if isinstance(name, str) else None


class SqlReservationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def lock_identity(self, event_id: uuid.UUID, identity_hash: str) -> None:
        key = func.hashtextextended(f"{event_id}:{identity_hash}", 0)
        await self._session.execute(select(func.pg_advisory_xact_lock(key)))

    async def by_key(self, buyer_id: uuid.UUID, idempotency_key: str) -> Reservation | None:
        return await self._one(
            select(ReservationRow).where(
                ReservationRow.buyer_id == buyer_id,
                ReservationRow.idempotency_key == idempotency_key,
            )
        )

    async def lock_active(self, buyer_id: uuid.UUID, event_id: uuid.UUID) -> bool:
        active = await self._session.scalar(
            select(ReservationRow.id)
            .where(
                ReservationRow.buyer_id == buyer_id,
                ReservationRow.event_id == event_id,
                ReservationRow.status == ReservationStatus.HELD.value,
            )
            .with_for_update()
        )
        return active is not None

    async def units_of_identity(self, event_id: uuid.UUID, identity_hash: str) -> int:
        counted = (ReservationStatus.HELD.value, ReservationStatus.CONFIRMED.value)
        units = await self._session.scalar(
            select(func.sum(ReservationItemRow.quantity))
            .join(ReservationRow, ReservationRow.id == ReservationItemRow.reservation_id)
            .join(UserRow, UserRow.id == ReservationRow.buyer_id)
            .where(
                UserRow.identity_hash == identity_hash,
                ReservationRow.event_id == event_id,
                ReservationRow.status.in_(counted),
            )
        )
        return units or 0

    async def add(self, reservation: Reservation) -> None:
        try:
            await self._session.execute(
                insert(ReservationRow).values(
                    id=reservation.id,
                    buyer_id=reservation.buyer_id,
                    event_id=reservation.event_id,
                    status=reservation.status.value,
                    created_at=reservation.created_at,
                    expires_at=reservation.expires_at,
                    total_cents=reservation.total_cents,
                    idempotency_key=reservation.idempotency_key,
                    idempotency_fingerprint=reservation.idempotency_fingerprint,
                )
            )
        except sqlalchemy.exc.IntegrityError as exc:
            conflict = _RESERVATION_CONFLICTS.get(_violated_constraint(exc) or "")
            if conflict is None:
                raise
            about = {"resource_type": "event", "resource_id": str(reservation.event_id)}
            raise conflict(log_context=about) from exc
        await self._session.execute(
            insert(ReservationItemRow),
            [
                {
                    "reservation_id": reservation.id,
                    "ticket_type_id": item.ticket_type_id,
                    "quantity": item.quantity,
                    "unit_price_cents": item.unit_price_cents,
                }
                for item in reservation.items
            ],
        )

    async def get(self, reservation_id: uuid.UUID) -> Reservation | None:
        return await self._one(select(ReservationRow).where(ReservationRow.id == reservation_id))

    async def get_for_update(self, reservation_id: uuid.UUID) -> Reservation | None:
        return await self._one(
            select(ReservationRow).where(ReservationRow.id == reservation_id).with_for_update()
        )

    async def save_status(self, reservation: Reservation) -> None:
        await self._session.execute(
            update(ReservationRow)
            .where(ReservationRow.id == reservation.id)
            .values(status=reservation.status.value)
            .execution_options(synchronize_session=False)
        )

    async def overdue_ids(self, before: datetime, *, limit: int) -> Sequence[uuid.UUID]:
        ids = await self._session.scalars(
            select(ReservationRow.id)
            .where(
                ReservationRow.status == ReservationStatus.HELD.value,
                ReservationRow.expires_at < before,
            )
            .order_by(ReservationRow.expires_at, ReservationRow.id)
            .limit(limit)
        )
        return ids.all()

    async def _one(self, query: Select[ReservationRow]) -> Reservation | None:
        row = await self._session.scalar(query.execution_options(populate_existing=True))
        if row is None:
            return None
        items = await self._session.scalars(
            select(ReservationItemRow)
            .where(ReservationItemRow.reservation_id == row.id)
            .order_by(ReservationItemRow.ticket_type_id)  # the lock order of ticket types
        )
        return Reservation(
            id=row.id,
            buyer_id=row.buyer_id,
            event_id=row.event_id,
            status=ReservationStatus(row.status),
            created_at=row.created_at,
            expires_at=row.expires_at,
            idempotency_key=row.idempotency_key,
            idempotency_fingerprint=row.idempotency_fingerprint,
            items=tuple(
                ReservationItem(item.ticket_type_id, item.quantity, item.unit_price_cents)
                for item in items
            ),
        )


def _payment(row: PaymentRow) -> Payment:
    return Payment(
        id=row.id,
        reservation_id=row.reservation_id,
        provider_ref=row.provider_ref,
        amount_cents=row.amount_cents,
        currency=row.currency,
        status=PaymentStatus(row.status),
        refund_reason=None if row.refund_reason is None else RefundReason(row.refund_reason),
    )


class SqlPaymentRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def pending_of(self, reservation_id: uuid.UUID) -> Payment | None:
        row = await self._session.scalar(
            select(PaymentRow)
            .where(
                PaymentRow.reservation_id == reservation_id,
                PaymentRow.status == PaymentStatus.PENDING.value,
            )
            .execution_options(populate_existing=True)
        )
        return None if row is None else _payment(row)

    async def add(self, payment: Payment) -> None:
        # uq_payments_reservation_pending is only the last barrier here: a violation is a bug.
        await self._session.execute(
            insert(PaymentRow).values(
                id=payment.id,
                reservation_id=payment.reservation_id,
                provider_ref=payment.provider_ref,
                status=payment.status.value,
                amount_cents=payment.amount_cents,
                currency=payment.currency,
            )
        )

    async def store_decision(
        self, decision: PaymentResult, *, decided_at: datetime, recover_at: datetime
    ) -> uuid.UUID | None:
        payment_id: uuid.UUID | None = await self._session.scalar(
            update(PaymentRow)
            .where(
                PaymentRow.provider_ref == decision.provider_ref,
                PaymentRow.status == PaymentStatus.PENDING.value,
                PaymentRow.raw_payload.is_(None),  # the first decision wins
            )
            .values(
                raw_payload=decision.to_stored(),
                payment_fingerprint=decision.payment_fingerprint,
                decided_at=decided_at,
                recover_at=recover_at,
            )
            .returning(PaymentRow.id)
            .execution_options(synchronize_session=False)
        )
        return payment_id

    async def by_provider_ref(self, provider_ref: uuid.UUID) -> DecidedPayment | None:
        row = (
            await self._session.execute(
                select(PaymentRow.id, PaymentRow.raw_payload).where(
                    PaymentRow.provider_ref == provider_ref
                )
            )
        ).one_or_none()
        if row is None:
            return None
        if row.raw_payload is None:
            raise RuntimeError(f"payment {row.id} has no decision and did not take this one")
        return DecidedPayment(row.id, PaymentResult.from_stored(row.raw_payload))

    async def unapplied(self, payment_id: uuid.UUID) -> UnappliedDecision | None:
        row = (
            await self._session.execute(
                select(ReservationRow.event_id, PaymentRow.raw_payload)
                .join(ReservationRow, ReservationRow.id == PaymentRow.reservation_id)
                .where(
                    PaymentRow.id == payment_id,
                    PaymentRow.status == PaymentStatus.PENDING.value,
                    PaymentRow.raw_payload.is_not(None),
                )
            )
        ).one_or_none()
        if row is None:
            return None
        return UnappliedDecision(row.event_id, PaymentResult.from_stored(row.raw_payload))

    async def lock_card(self, event_id: uuid.UUID, payment_fingerprint: str) -> None:
        key = func.hashtextextended(f"{event_id}:{payment_fingerprint}", 0)
        await self._session.execute(select(func.pg_advisory_xact_lock(key)))

    async def get_for_update(self, payment_id: uuid.UUID) -> Payment | None:
        row = await self._session.scalar(
            select(PaymentRow)
            .where(PaymentRow.id == payment_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return None if row is None else _payment(row)

    async def units_of_card(self, event_id: uuid.UUID, payment_fingerprint: str) -> int:
        units = await self._session.scalar(
            select(func.sum(ReservationItemRow.quantity))
            .join(ReservationRow, ReservationRow.id == ReservationItemRow.reservation_id)
            .join(PaymentRow, PaymentRow.reservation_id == ReservationRow.id)
            .where(
                PaymentRow.payment_fingerprint == payment_fingerprint,
                PaymentRow.status == PaymentStatus.APPROVED.value,
                ReservationRow.event_id == event_id,
                ReservationRow.status == ReservationStatus.CONFIRMED.value,
            )
        )
        return units or 0

    async def save_outcome(self, payment: Payment) -> None:
        await self._session.execute(
            update(PaymentRow)
            .where(PaymentRow.id == payment.id)
            .values(status=payment.status.value, refund_reason=payment.refund_reason)
            .execution_options(synchronize_session=False)
        )

    async def due_ids(self, now: datetime, *, limit: int) -> Sequence[uuid.UUID]:
        ids = await self._session.scalars(
            select(PaymentRow.id)
            .where(
                PaymentRow.status == PaymentStatus.PENDING.value,
                PaymentRow.raw_payload.is_not(None),
                PaymentRow.recover_at <= now,
            )
            .order_by(PaymentRow.recover_at, PaymentRow.id)
            .limit(limit)
        )
        return ids.all()

    async def move_back(self, payment_id: uuid.UUID, *, now: datetime) -> None:
        exponent = func.least(PaymentRow.recovery_attempts, RECOVER_MAX_EXPONENT)
        wait = func.least(RECOVER_AFTER * func.power(2, exponent), RECOVER_AT_MOST)
        await self._session.execute(
            update(PaymentRow)
            .where(
                PaymentRow.id == payment_id,
                # It may have been applied since it was sent; then there is nothing to recover.
                PaymentRow.status == PaymentStatus.PENDING.value,
            )
            .values(recover_at=now + wait, recovery_attempts=PaymentRow.recovery_attempts + 1)
            .execution_options(synchronize_session=False)
        )


class SqlTicketRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add_all(self, tickets: Sequence[Ticket]) -> None:
        await self._session.execute(
            insert(TicketRow),
            [
                {
                    "id": ticket.id,
                    "reservation_id": ticket.reservation_id,
                    "ticket_type_id": ticket.ticket_type_id,
                    "holder_id": ticket.holder_id,
                    "jti": ticket.jti,
                    "status": ticket.status.value,
                    "recover_at": ticket.recover_at,
                }
                for ticket in tickets
            ],
        )


class SqlOutbox:
    def __init__(self, session: AsyncSession, correlation_id: uuid.UUID | None) -> None:
        self._session = session
        self._correlation_id = correlation_id

    async def add(self, event: DomainEvent) -> None:
        await self._session.execute(
            insert(OutboxEventRow).values(
                id=new_id(),
                type=event.type.value,
                payload=dict(event.payload),
                correlation_id=self._correlation_id,
            )
        )


class SqlUnitOfWork:
    def __init__(self, session: AsyncSession, correlation_id: uuid.UUID | None) -> None:
        self.users = SqlUserRepository(session)
        self.events = SqlEventRepository(session)
        self.reservations = SqlReservationRepository(session)
        self.payments = SqlPaymentRepository(session)
        self.tickets = SqlTicketRepository(session)
        self.outbox = SqlOutbox(session, correlation_id)


class SqlTransactions:
    def __init__(self, session: AsyncSession, *, correlation_id: uuid.UUID | None = None) -> None:
        self._session = session
        self._correlation_id = correlation_id

    def __call__(self) -> AbstractAsyncContextManager[UnitOfWork]:
        return self._transaction()

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[UnitOfWork]:
        # Nothing is sent between the end of the block and COMMIT, because the repositories execute
        # their statements at once. So a failure before this turns True stored nothing.
        commit_sent = False
        try:
            async with self._session.begin():
                yield SqlUnitOfWork(self._session, self._correlation_id)
                commit_sent = True
        except sqlalchemy.exc.DBAPIError as exc:
            translated = _translate(exc, commit_sent=commit_sent)
            if translated is None:
                raise
            raise translated from exc
        except (
            # Raised while connecting, before SQLAlchemy wraps anything, or by a full pool.
            asyncpg.PostgresError,
            asyncpg.InterfaceError,
            sqlalchemy.exc.TimeoutError,
            OSError,
        ) as exc:
            failure = CommitOutcomeUnknown if commit_sent else DependencyUnavailable
            raise failure(log_context={"dependency": "postgres"}) from exc
