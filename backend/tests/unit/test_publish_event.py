"""PublishEvent: what happens around its commit (F5 step 1 in docs/spec/04-flows.md)."""

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.domain.audit import AuditAction
from app.domain.events import Event, TicketType
from app.domain.ids import new_id
from app.ports.errors import DependencyUnavailable
from app.services.organizer_events import PublishEvent
from tests.fakes.audit import InMemoryAuditTrail
from tests.fakes.failures import InMemoryFailureLog
from tests.fakes.stock import InMemoryStockCounter

NOW = datetime(2030, 1, 1, tzinfo=UTC)


class _Transactions:
    """One event with one ticket type; `commits = False` fails the commit."""

    def __init__(self, event: Event, ticket_type: TicketType, *, commits: bool) -> None:
        self._event, self._ticket_type, self._commits = event, ticket_type, commits

    @asynccontextmanager
    async def __call__(self) -> AsyncIterator[Any]:
        async def get_for_update(event_id: uuid.UUID) -> Event:
            return self._event

        async def ticket_types(event_id: uuid.UUID) -> list[TicketType]:
            return [self._ticket_type]

        async def ignore(_: object) -> None:
            return None

        events = SimpleNamespace(
            get_for_update=get_for_update, ticket_types=ticket_types, save=ignore
        )
        yield SimpleNamespace(events=events, outbox=SimpleNamespace(add=ignore))
        if not self._commits:
            raise DependencyUnavailable(log_context={"dependency": "postgres"})


async def test_nothing_is_announced_when_the_commit_fails() -> None:
    event = Event(
        id=new_id(),
        organizer_id=new_id(),
        title="t",
        description="d",
        city="c",
        venue="v",
        starts_at=NOW + timedelta(days=1),
    )
    ticket_type = TicketType(new_id(), event.id, "General", 100, 10)
    audit, stock, failures = InMemoryAuditTrail(), InMemoryStockCounter(), InMemoryFailureLog()

    def service(*, commits: bool) -> PublishEvent:
        transactions = _Transactions(event, ticket_type, commits=commits)
        return PublishEvent(transactions, audit, stock, failures, lambda: NOW)

    with pytest.raises(DependencyUnavailable):
        await service(commits=False).execute(event.organizer_id, event.id)
    # Raised, so the API logs it: absorbing it here too would log it twice.
    assert (audit.events, stock.units, failures.errors) == ([], {}, [])

    event.status = type(event.status).DRAFT  # what the rollback left in the database
    await service(commits=True).execute(event.organizer_id, event.id)
    assert [e.event for e in audit.events] == [AuditAction.EVENT_PUBLISHED]
    assert stock.units == {ticket_type.id: 10}
