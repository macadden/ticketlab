"""Events and ticket types of an organizer (CU-02, CU-04; docs/spec/06-api.md).

Every use case checks ownership: somebody else's event is audited as authz.denied and answered as
404 not_found (15-errors.md, "Handler pipeline"). Changes lock the event row first, so the status
check and the limit of ten ticket types hold under concurrency.
"""

import uuid
from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime

from app.domain.audit import AuditAction, AuditEvent, Operation, Outcome, ResourceType
from app.domain.errors import AuthzDenial, NotFound
from app.domain.events import (
    Event,
    EventChanges,
    EventStatus,
    TicketType,
    ensure_ticket_type_slot,
    validate_schedule,
)
from app.domain.ids import new_id
from app.domain.outbox import event_published, event_updated
from app.ports.audit import AuditTrail
from app.ports.errors import DependencyUnavailable
from app.ports.failures import FailureLog
from app.ports.persistence import Transactions, UnitOfWork
from app.ports.stock import StockCounter
from app.services.changes import Change, audited_change

type Clock = Callable[[], datetime]


@dataclass(frozen=True, slots=True)
class NewEvent:
    title: str
    description: str
    city: str
    venue: str
    starts_at: datetime
    on_sale_at: datetime | None


@dataclass(frozen=True, slots=True)
class NewTicketType:
    name: str
    price_cents: int
    capacity: int


@dataclass(frozen=True, slots=True)
class EventWithTicketTypes:
    event: Event
    ticket_types: Sequence[TicketType]


@dataclass(frozen=True, slots=True)
class EventPage:
    items: Sequence[Event]
    total: int


class _OrganizerUseCase:
    def __init__(self, transactions: Transactions, audit_trail: AuditTrail) -> None:
        self._transactions = transactions
        self._audit_trail = audit_trail

    def _owned(self, event: Event | None, organizer_id: uuid.UUID, operation: Operation) -> Event:
        if event is None:
            raise NotFound()
        if event.organizer_id != organizer_id:
            self._audit_trail.record(
                AuditEvent(
                    event=AuditAction.AUTHZ_DENIED,
                    operation=operation,
                    outcome=Outcome.FAILURE,
                    level="warning",
                    resource_type=ResourceType.EVENT,
                    resource_id=event.id,
                    reason=AuthzDenial.NOT_OWNER.value,
                )
            )
            raise NotFound()
        return event

    def _change(self) -> AbstractAsyncContextManager[tuple[UnitOfWork, Change]]:
        return audited_change(self._transactions, self._audit_trail)


def _stores(
    change: Change,
    action: AuditAction,
    operation: Operation,
    resource_type: ResourceType,
    resource_id: uuid.UUID,
) -> None:
    change.stores(
        AuditEvent(
            event=action,
            operation=operation,
            outcome=Outcome.SUCCESS,
            resource_type=resource_type,
            resource_id=resource_id,
        )
    )


class CreateEvent(_OrganizerUseCase):
    def __init__(self, transactions: Transactions, audit_trail: AuditTrail, clock: Clock) -> None:
        super().__init__(transactions, audit_trail)
        self._clock = clock

    async def execute(self, organizer_id: uuid.UUID, new: NewEvent) -> EventWithTicketTypes:
        validate_schedule(new.starts_at, new.on_sale_at, self._clock())
        event = Event(
            id=new_id(),
            organizer_id=organizer_id,
            title=new.title,
            description=new.description,
            city=new.city,
            venue=new.venue,
            starts_at=new.starts_at,
            on_sale_at=new.on_sale_at,
        )
        async with self._change() as (uow, change):
            await uow.events.add(event)
            _stores(
                change,
                AuditAction.EVENT_CREATED,
                Operation.EVENT_CREATE,
                ResourceType.EVENT,
                event.id,
            )
        return EventWithTicketTypes(event, ())


class UpdateEvent(_OrganizerUseCase):
    def __init__(self, transactions: Transactions, audit_trail: AuditTrail, clock: Clock) -> None:
        super().__init__(transactions, audit_trail)
        self._clock = clock

    async def execute(
        self, organizer_id: uuid.UUID, event_id: uuid.UUID, changes: EventChanges
    ) -> EventWithTicketTypes:
        async with self._change() as (uow, change):
            event = self._owned(
                await uow.events.get_for_update(event_id), organizer_id, Operation.EVENT_UPDATE
            )
            changed = event.edit(changes, self._clock())
            ticket_types = await uow.events.ticket_types(event_id)
            if changed:
                await uow.events.save(event)
                if event.status is EventStatus.PUBLISHED:
                    await uow.outbox.add(event_updated(event, ticket_types))
                _stores(
                    change,
                    AuditAction.EVENT_UPDATED,
                    Operation.EVENT_UPDATE,
                    ResourceType.EVENT,
                    event.id,
                )
        return EventWithTicketTypes(event, ticket_types)


class PublishEvent(_OrganizerUseCase):
    """CU-04 (F5 step 1 in docs/spec/04-flows.md)."""

    def __init__(
        self,
        transactions: Transactions,
        audit_trail: AuditTrail,
        stock: StockCounter,
        failure_log: FailureLog,
        clock: Clock,
    ) -> None:
        super().__init__(transactions, audit_trail)
        self._stock = stock
        self._failure_log = failure_log
        self._clock = clock

    async def execute(self, organizer_id: uuid.UUID, event_id: uuid.UUID) -> EventWithTicketTypes:
        async with self._change() as (uow, change):
            event = self._owned(
                await uow.events.get_for_update(event_id), organizer_id, Operation.EVENT_PUBLISH
            )
            ticket_types = await uow.events.ticket_types(event_id)
            event.publish(len(ticket_types), self._clock())
            await uow.events.save(event)
            await uow.outbox.add(event_published(event, ticket_types))
            _stores(
                change,
                AuditAction.EVENT_PUBLISHED,
                Operation.EVENT_PUBLISH,
                ResourceType.EVENT,
                event.id,
            )
        try:
            await self._stock.initialise({t.id: t.available for t in ticket_types})
        except DependencyUnavailable as exc:
            # The event is published: that is never undone or reported as a failure. The first
            # reservation loads a missing counter from PostgreSQL (F1).
            self._failure_log.handled(exc)
        return EventWithTicketTypes(event, ticket_types)


class GetOrganizerEvent(_OrganizerUseCase):
    async def execute(self, organizer_id: uuid.UUID, event_id: uuid.UUID) -> EventWithTicketTypes:
        async with self._transactions() as uow:
            event = self._owned(await uow.events.get(event_id), organizer_id, Operation.EVENT_READ)
            return EventWithTicketTypes(event, await uow.events.ticket_types(event_id))


class ListOrganizerEvents(_OrganizerUseCase):
    async def execute(self, organizer_id: uuid.UUID, *, page: int, page_size: int) -> EventPage:
        async with self._transactions() as uow:
            items, total = await uow.events.of_organizer(
                organizer_id, limit=page_size, offset=(page - 1) * page_size
            )
        return EventPage(items, total)


class AddTicketType(_OrganizerUseCase):
    async def execute(
        self, organizer_id: uuid.UUID, event_id: uuid.UUID, new: NewTicketType
    ) -> TicketType:
        operation = Operation.TICKET_TYPE_CREATE
        async with self._change() as (uow, change):
            event = self._owned(await uow.events.get_for_update(event_id), organizer_id, operation)
            event.ensure_ticket_types_editable(operation)
            ensure_ticket_type_slot(len(await uow.events.ticket_types(event_id)))
            ticket_type = TicketType(
                id=new_id(),
                event_id=event_id,
                name=new.name,
                price_cents=new.price_cents,
                capacity=new.capacity,
            )
            await uow.events.add_ticket_type(ticket_type)
            _stores(
                change,
                AuditAction.TICKET_TYPE_CREATED,
                operation,
                ResourceType.TICKET_TYPE,
                ticket_type.id,
            )
        return ticket_type


class DeleteTicketType(_OrganizerUseCase):
    async def execute(
        self, organizer_id: uuid.UUID, event_id: uuid.UUID, ticket_type_id: uuid.UUID
    ) -> None:
        operation = Operation.TICKET_TYPE_DELETE
        async with self._change() as (uow, change):
            event = self._owned(await uow.events.get_for_update(event_id), organizer_id, operation)
            event.ensure_ticket_types_editable(operation)
            if not await uow.events.delete_ticket_type(event_id, ticket_type_id):
                raise NotFound()
            _stores(
                change,
                AuditAction.TICKET_TYPE_DELETED,
                operation,
                ResourceType.TICKET_TYPE,
                ticket_type_id,
            )
