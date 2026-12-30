"""Transactions that write, with their audit event (docs/spec/14-logging.md, "Log once"; S-16).

A use case that writes opens its transaction with audited_change and declares its events next to the
write: at least one success and, when a decision was refused for a reason worth recording, the
failure that explains it. Once the change is committed all of them are recorded, in that order. When
COMMIT was sent and nobody knows whether it was stored, the successes become one
commit.outcome_unknown and the failures stay: they were found whatever happened to the COMMIT.
Nothing is recorded when no event was declared (nothing changed) or when the change was certainly
not stored.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from app.domain.audit import AuditEvent, Outcome
from app.ports.audit import AuditTrail
from app.ports.errors import CommitOutcomeUnknown
from app.ports.persistence import Transactions, UnitOfWork


class Change:
    """What a transaction stores, declared before its COMMIT."""

    def __init__(self) -> None:
        self.events: tuple[AuditEvent, ...] = ()

    def stores(self, first: AuditEvent, *others: AuditEvent) -> None:
        """Called once per transaction, with everything it stores."""
        if self.events:
            raise RuntimeError("a transaction declares its events once")  # never drop one silently
        events = (first, *others)
        if all(event.outcome is not Outcome.SUCCESS for event in events):
            # After an unknown COMMIT nothing would say that a change was attempted.
            raise RuntimeError("a stored change declares a success")
        self.events = events

    def unknown(self) -> list[AuditEvent]:
        """The events that hold whether or not the change was stored."""
        first_success = next((e for e in self.events if e.outcome is Outcome.SUCCESS), None)
        return [
            event.as_unknown() if event is first_success else event
            for event in self.events
            if event is first_success or event.outcome is not Outcome.SUCCESS
        ]


@asynccontextmanager
async def audited_change(
    transactions: Transactions, audit_trail: AuditTrail
) -> AsyncIterator[tuple[UnitOfWork, Change]]:
    change = Change()
    commit_sent = False
    try:
        async with transactions() as uow:
            yield uow, change
            commit_sent = True  # nothing is awaited between here and COMMIT
    except CommitOutcomeUnknown:
        _record_unknown(audit_trail, change)
        raise
    except asyncio.CancelledError:
        if commit_sent:
            _record_unknown(audit_trail, change)
        raise
    for event in change.events:
        audit_trail.record(event)


def _record_unknown(audit_trail: AuditTrail, change: Change) -> None:
    for event in change.unknown():
        audit_trail.record(event)
