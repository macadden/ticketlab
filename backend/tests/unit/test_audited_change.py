"""audited_change: which end of a transaction leaves which audit event (14-logging.md; S-16)."""

import asyncio
import dataclasses
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest

from app.domain.audit import (
    ActorType,
    AuditAction,
    AuditEvent,
    Operation,
    Outcome,
    ResourceType,
)
from app.domain.ids import new_id
from app.infrastructure.errors import TransactionAborted
from app.ports.errors import CommitOutcomeUnknown, DependencyUnavailable
from app.services.changes import audited_change
from tests.fakes.audit import InMemoryAuditTrail

EVENT = AuditEvent(
    event=AuditAction.USER_PROVISIONED,
    operation=Operation.USER_PROVISION,
    outcome=Outcome.SUCCESS,
    actor_type=ActorType.BUYER,
    actor_id=new_id(),
    resource_type=ResourceType.USER,
    resource_id=new_id(),
    fields={"subject_hash": "0123456789abcdef"},
)

FINDING = AuditEvent(
    event=AuditAction.RESERVATION_REJECTED,
    operation=Operation.RESERVATION_CREATE,
    outcome=Outcome.FAILURE,
)
LAST = dataclasses.replace(EVENT, resource_id=new_id())


class _Transactions:
    """`commit` is what the COMMIT raises, if anything."""

    def __init__(self, commit: BaseException | None = None) -> None:
        self._commit = commit

    @asynccontextmanager
    async def __call__(self) -> AsyncIterator[Any]:
        yield None
        if self._commit is not None:
            raise self._commit


async def test_a_commit_records_the_declared_event() -> None:
    audit = InMemoryAuditTrail()
    async with audited_change(_Transactions(), audit) as (_, change):
        change.stores(EVENT)
        assert audit.events == []  # not before the commit
    assert audit.events == [EVENT]


@pytest.mark.parametrize("raised", [CommitOutcomeUnknown(), asyncio.CancelledError()])
async def test_an_unknown_outcome_replaces_the_declared_event(raised: BaseException) -> None:
    audit = InMemoryAuditTrail()
    with pytest.raises(type(raised)) as caught:
        async with audited_change(_Transactions(raised), audit) as (_, change):
            change.stores(EVENT)
    assert caught.value is raised
    assert audit.events == [EVENT.as_unknown()]


@pytest.mark.parametrize("raised", [None, CommitOutcomeUnknown(), asyncio.CancelledError()])
async def test_nothing_declared_records_nothing(raised: BaseException | None) -> None:
    audit = InMemoryAuditTrail()
    try:
        async with audited_change(_Transactions(raised), audit):
            pass
    except (CommitOutcomeUnknown, asyncio.CancelledError) as exc:
        assert exc is raised
    assert audit.events == []


@pytest.mark.parametrize("refusal", [DependencyUnavailable(), TransactionAborted()])
async def test_a_refused_commit_records_nothing(refusal: Exception) -> None:
    audit = InMemoryAuditTrail()
    with pytest.raises(type(refusal)):
        async with audited_change(_Transactions(refusal), audit) as (_, change):
            change.stores(EVENT)
    assert audit.events == []


@pytest.mark.parametrize("raised", [DependencyUnavailable(), asyncio.CancelledError()])
async def test_a_failure_before_commit_records_nothing(raised: BaseException) -> None:
    audit = InMemoryAuditTrail()
    with pytest.raises(type(raised)):
        async with audited_change(_Transactions(), audit) as (_, change):
            change.stores(EVENT)
            raise raised
    assert audit.events == []


async def test_a_commit_records_every_declared_event_in_order() -> None:
    audit = InMemoryAuditTrail()
    async with audited_change(_Transactions(), audit) as (_, change):
        change.stores(FINDING, EVENT, LAST)
        assert audit.events == []
    assert audit.events == [FINDING, EVENT, LAST]


@pytest.mark.parametrize("raised", [CommitOutcomeUnknown(), asyncio.CancelledError()])
async def test_an_unknown_outcome_keeps_the_findings_and_replaces_the_successes_once(
    raised: BaseException,
) -> None:
    audit = InMemoryAuditTrail()
    with pytest.raises(type(raised)):
        async with audited_change(_Transactions(raised), audit) as (_, change):
            change.stores(FINDING, EVENT, LAST)
    assert audit.events == [FINDING, EVENT.as_unknown()]


async def test_a_change_without_a_success_is_refused() -> None:
    audit = InMemoryAuditTrail()
    with pytest.raises(RuntimeError, match="success"):
        async with audited_change(_Transactions(), audit) as (_, change):
            change.stores(FINDING)
    assert audit.events == []


async def test_a_second_call_is_refused_instead_of_replacing_the_first() -> None:
    audit = InMemoryAuditTrail()
    with pytest.raises(RuntimeError):
        async with audited_change(_Transactions(), audit) as (_, change):
            change.stores(EVENT)
            change.stores(EVENT)
    assert audit.events == []


def test_the_unknown_event_keeps_only_the_listed_fields() -> None:
    declared = AuditEvent(
        event=AuditAction.RESERVATION_CREATED,
        operation=Operation.RESERVATION_CREATE,
        outcome=Outcome.SUCCESS,
        reason="anything",
        fields={"subject_hash": "0123456789abcdef", "quantity": 2, "a_new_field": "x"},
    )
    unknown = declared.as_unknown()
    assert unknown.fields == {"subject_hash": "0123456789abcdef"}
    assert unknown.reason is None
