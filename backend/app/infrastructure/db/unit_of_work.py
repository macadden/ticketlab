"""SQLAlchemy unit of work and repositories (app/ports/persistence.py; 10-design.md).

One AsyncSession per request, one `session.begin()` block per use case. Rows are mapped to domain
entities explicitly; driver errors never leave this module (15-errors.md, principle 6).
"""

import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager

import asyncpg  # type: ignore[import-untyped]
import sqlalchemy.exc
from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.errors import TicketLabError
from app.domain.events import Event, EventStatus, TicketType
from app.domain.ids import new_id
from app.domain.outbox import DomainEvent
from app.domain.users import User
from app.infrastructure.db.models import (
    EventRow,
    EventStaffRow,
    OutboxEventRow,
    TicketTypeRow,
    UserRow,
)
from app.infrastructure.errors import DependencyUnavailable, TransactionAborted
from app.ports.persistence import UnitOfWork

# deadlock_detected and serialization_failure: nothing was committed.
_ABORTED = frozenset({"40P01", "40001"})
# Connection, resources, operator intervention (statement_timeout included) and system errors.
_UNAVAILABLE_CLASSES = ("08", "53", "57", "58")


def _translate(exc: sqlalchemy.exc.DBAPIError) -> TicketLabError | None:
    sqlstate = getattr(exc.orig, "sqlstate", None)
    if sqlstate in _ABORTED:
        return TransactionAborted(log_context={"dependency": "postgres"})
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
        self.outbox = SqlOutbox(session, correlation_id)


class SqlTransactions:
    def __init__(self, session: AsyncSession, *, correlation_id: uuid.UUID | None = None) -> None:
        self._session = session
        self._correlation_id = correlation_id

    def __call__(self) -> AbstractAsyncContextManager[UnitOfWork]:
        return self._transaction()

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[UnitOfWork]:
        try:
            async with self._session.begin():
                yield SqlUnitOfWork(self._session, self._correlation_id)
        except sqlalchemy.exc.DBAPIError as exc:
            translated = _translate(exc)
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
            raise DependencyUnavailable(log_context={"dependency": "postgres"}) from exc
