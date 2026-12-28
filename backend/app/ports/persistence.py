"""Repositories and the unit of work (docs/spec/10-design.md, "Use cases").

`Transactions` opens one transaction per use case: it commits when the block ends and rolls back on
any exception. Implementations translate driver errors into DependencyUnavailable or
TransactionAborted (15-errors.md, principle 6). Audit events are recorded after the block, once the
change is committed.
"""

import uuid
from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager
from typing import Protocol

from app.domain.events import Event, TicketType
from app.domain.outbox import DomainEvent
from app.domain.users import User


class UserRepository(Protocol):
    async def by_subject(self, issuer: str, subject: str) -> User | None: ...

    async def add_if_absent(self, user: User, issuer: str, subject: str) -> bool:
        """Insert unless any unique constraint already holds a row; True when it was inserted."""
        ...

    async def link_door_staff(self, user: User) -> None:
        """Fill staff_id on the pending door assignments of the user's email (F0 step 5)."""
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


class Outbox(Protocol):
    async def add(self, event: DomainEvent) -> None: ...


class UnitOfWork(Protocol):
    @property
    def users(self) -> UserRepository: ...

    @property
    def events(self) -> EventRepository: ...

    @property
    def outbox(self) -> Outbox: ...


class Transactions(Protocol):
    def __call__(self) -> AbstractAsyncContextManager[UnitOfWork]: ...
