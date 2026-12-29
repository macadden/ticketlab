"""Transactions that write, with their audit event (docs/spec/14-logging.md, "Log once"; S-16).

A use case that writes opens its transaction with audited_change and declares its success event
next to the write. Exactly one line follows: that event once the change is committed, or
commit.outcome_unknown when COMMIT was sent and nobody knows whether it was stored. Nothing is
recorded when no event was declared (nothing changed) or when the change was certainly not stored.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from app.domain.audit import AuditEvent
from app.ports.audit import AuditTrail
from app.ports.errors import CommitOutcomeUnknown
from app.ports.persistence import Transactions, UnitOfWork


class Change:
    """What a transaction stores, declared before its COMMIT."""

    def __init__(self) -> None:
        self.event: AuditEvent | None = None

    def stores(self, event: AuditEvent) -> None:
        if self.event is not None:
            raise RuntimeError("a transaction declares one audit event")  # never drop one silently
        self.event = event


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
    if change.event is not None:
        audit_trail.record(change.event)


def _record_unknown(audit_trail: AuditTrail, change: Change) -> None:
    if change.event is not None:
        audit_trail.record(change.event.as_unknown())
