"""Cancelling, its races and the abandonment penalty over real PostgreSQL and Redis (F1; S-23)."""

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.domain.audit import AuditAction
from app.domain.errors import (
    InvalidReservationTransition,
    ReservationAlreadyActive,
    ReservationCooldown,
)
from app.domain.reservations import ReservationStatus
from app.infrastructure.db.models import TicketTypeRow
from app.infrastructure.db.unit_of_work import SqlTransactions
from app.ports.errors import CommitOutcomeUnknown, DependencyUnavailable
from tests.fakes.abandonment import InMemoryAbandonmentCounter
from tests.fakes.stock import InMemoryStockCounter
from tests.integration.box_office import BoxOffice, open_box_office
from tests.integration.conftest import Stack
from tests.integration.lossy_proxy import lossy_proxy

HELD, EXPIRED = ReservationStatus.HELD, ReservationStatus.EXPIRED
CANCELLED = ReservationStatus.CANCELLED


@pytest.fixture
async def office(migrated_stack: Stack) -> AsyncIterator[BoxOffice]:
    async with open_box_office(migrated_stack.settings) as opened:
        yield opened


def _cancellations(office: BoxOffice) -> int:
    return len(office.audit.of(AuditAction.RESERVATION_CANCELLED))


# --- Races ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("first", ["cancel", "expire"])
async def test_a_cancellation_and_an_expiry_release_and_count_once(
    office: BoxOffice, first: str
) -> None:
    event_id, [ticket] = await office.event(10)
    # Units of somebody else: without them held >= 0 would refuse a double release and hide it.
    await office.reserve(await office.buyer(), event_id, {ticket: 4})
    buyer = await office.buyer()
    reservation = (await office.reserve(buyer, event_id, {ticket: 2})).reservation
    office.clock = lambda: reservation.expires_at
    calls = {
        "cancel": lambda: office.cancel(buyer, reservation.id),
        "expire": lambda: office.expire(reservation.id),
    }
    [second] = calls.keys() - {first}
    async with office.engine.connect() as holder:
        # The first one stops with the reservation row locked, before it can commit.
        await holder.execute(
            select(TicketTypeRow.id).where(TicketTypeRow.id == ticket).with_for_update()
        )
        one = asyncio.create_task(calls[first]())  # type: ignore[arg-type]
        await office.wait_for_lock_waiters(1, "UPDATE ticket_types%")
        two = asyncio.create_task(calls[second]())  # type: ignore[arg-type]
        await office.wait_for_lock_waiters(1, "%reservations%")
        await holder.rollback()
        results = await asyncio.gather(one, two, return_exceptions=True)
    assert await office.state(ticket) == (4, 6)
    assert await office.abandoned(buyer, event_id) == 1
    if first == "cancel":
        assert results == [None, False]
        assert await office.statuses(buyer) == [CANCELLED]
    else:
        assert results[0] is True
        assert isinstance(results[1], InvalidReservationTransition)
        assert await office.statuses(buyer) == [EXPIRED]


async def test_a_new_reservation_waits_for_the_cancellation_of_the_old_one(
    office: BoxOffice,
) -> None:
    event_id, [first, second] = await office.event(10, 10)
    buyer = await office.buyer()
    old = (await office.reserve(buyer, event_id, {first: 1, second: 1})).reservation
    async with office.engine.connect() as holder:
        # The cancellation has the reservation row and waits for `first`; it still needs `second`.
        await holder.execute(
            select(TicketTypeRow.id).where(TicketTypeRow.id == first).with_for_update()
        )
        cancelling = asyncio.create_task(office.cancel(buyer, old.id))
        await office.wait_for_lock_waiters(1, "UPDATE ticket_types%")
        # If this took `second` before waiting for the old reservation: 40P01.
        reserving = asyncio.create_task(office.reserve(buyer, event_id, {second: 3}))
        await office.wait_for_lock_waiters(1, "%reservations%")
        await holder.rollback()
        cancelled, created = await asyncio.gather(cancelling, reserving, return_exceptions=True)
    assert cancelled is None
    assert not isinstance(created, BaseException), repr(created)
    assert await office.statuses(buyer) == [CANCELLED, HELD]
    assert (await office.state(first), await office.state(second)) == ((0, 10), (3, 7))


async def test_a_cancellation_waits_for_a_new_reservation_that_is_refused(
    office: BoxOffice,
) -> None:
    event_id, [ticket] = await office.event(10)
    buyer = await office.buyer()
    old = (await office.reserve(buyer, event_id, {ticket: 2})).reservation
    async with office.infrastructure.resources.sessions() as session:
        with pytest.raises(ReservationAlreadyActive):
            async with SqlTransactions(session)() as reserving:  # F1, steps 7.1 and 7.2
                await reserving.reservations.lock_identity(event_id, buyer.identity_hash)
                assert await reserving.reservations.lock_active(buyer.id, event_id)
                cancelling = asyncio.create_task(office.cancel(buyer, old.id))
                await office.wait_for_lock_waiters(1, "%reservations%")
                raise ReservationAlreadyActive()
    await cancelling
    assert await office.statuses(buyer) == [CANCELLED]
    assert await office.state(ticket) == (0, 10)


async def test_two_cancellations_at_once_act_once(office: BoxOffice) -> None:
    event_id, [ticket] = await office.event(10)
    await office.reserve(await office.buyer(), event_id, {ticket: 4})
    buyer = await office.buyer()
    reservation = (await office.reserve(buyer, event_id, {ticket: 2})).reservation
    await asyncio.gather(*(office.cancel(buyer, reservation.id) for _ in range(3)))
    assert await office.state(ticket) == (4, 6)
    assert (await office.abandoned(buyer, event_id), _cancellations(office)) == (1, 1)


# --- Repeated, late and unknown -------------------------------------------------------------------


async def test_an_overdue_hold_can_be_cancelled(office: BoxOffice) -> None:
    event_id, [ticket] = await office.event(10)
    buyer = await office.buyer()
    real, office.clock = office.clock, lambda: real() - timedelta(minutes=11)
    reservation = (await office.reserve(buyer, event_id, {ticket: 2})).reservation
    office.clock = real
    assert reservation.is_overdue(office.clock())
    await office.cancel(buyer, reservation.id)
    assert await office.statuses(buyer) == [CANCELLED]
    assert await office.state(ticket) == (0, 10)
    assert await office.expire(reservation.id) is False
    assert await office.abandoned(buyer, event_id) == 1


async def test_a_cancellation_repeated_after_a_lost_commit_answer(migrated_stack: Stack) -> None:
    settings = migrated_stack.settings
    async with (
        lossy_proxy(settings.db_host, settings.db_port) as proxy,
        open_box_office(settings, db_host="127.0.0.1", db_port=proxy.port) as office,
    ):
        event_id, [ticket] = await office.event(10)
        buyer = await office.buyer()
        reservation = (await office.reserve(buyer, event_id, {ticket: 2})).reservation
        proxy.lose_answer_after(b"UPDATE ticket_types", b"COMMIT")
        with pytest.raises(CommitOutcomeUnknown):
            await office.cancel(buyer, reservation.id)
        await office.cancel(buyer, reservation.id)  # it finds CANCELLED: the answer is 204
        assert await office.statuses(buyer) == [CANCELLED]
        # Accepted: the count is lost, and the units stay hidden until reconcile_stock.
        assert await office.state(ticket) == (0, 8)
        assert (await office.abandoned(buyer, event_id), _cancellations(office)) == (0, 0)


# --- Redis failing after the commit ---------------------------------------------------------------


@pytest.mark.parametrize("ending", ["cancel", "expire"])
@pytest.mark.parametrize("broken", ["count", "release"])
async def test_each_step_after_the_commit_fails_on_its_own(
    office: BoxOffice, ending: str, broken: str
) -> None:
    event_id, [ticket] = await office.event(10)
    buyer = await office.buyer()
    reservation = (await office.reserve(buyer, event_id, {ticket: 2})).reservation
    if broken == "count":
        office.abandonments = abandonments = InMemoryAbandonmentCounter()
        abandonments.available = False
    else:
        office.stock = stock = InMemoryStockCounter()
        stock.available = False
    if ending == "cancel":
        await office.cancel(buyer, reservation.id)
    else:
        office.clock = lambda: reservation.expires_at
        assert await office.expire(reservation.id) is True
    [absorbed] = office.failures.errors
    assert absorbed.log_context == {"dependency": "redis"}
    # The other step still ran.
    counted, units = await office.abandoned(buyer, event_id), await office.counter(ticket)
    assert (counted, units) == ((0, 10) if broken == "count" else (1, 8))


# --- The penalty (S-23) ---------------------------------------------------------------------------


async def _abandon_twice(office: BoxOffice, event_id: uuid.UUID, ticket: uuid.UUID) -> str:
    """The identity that is now blocked in the event, after using two accounts."""
    ana = await office.buyer()
    clone = await office.buyer(identity=ana.identity_hash, issuer="urn:other")
    for account in (ana, clone):
        reservation = (await office.reserve(account, event_id, {ticket: 1}, key="k")).reservation
        await office.cancel(account, reservation.id)
    return ana.identity_hash


async def test_the_penalty_follows_the_identity_not_the_account(office: BoxOffice) -> None:
    event_id, [ticket] = await office.event(10)
    identity = await _abandon_twice(office, event_id, ticket)
    third = await office.buyer(identity=identity, issuer="urn:third")
    with pytest.raises(ReservationCooldown) as caught:
        await office.reserve(third, event_id, {ticket: 1})
    assert caught.value.log_context == {"resource_type": "event", "resource_id": str(event_id)}
    assert await office.state(ticket) == (0, 10)
    await office.reserve(await office.buyer(), event_id, {ticket: 1})  # anybody else may


async def test_nothing_is_reserved_when_the_penalty_cannot_be_read(office: BoxOffice) -> None:
    # S-27: an unknown penalty is not "no penalty".
    event_id, [ticket] = await office.event(10)
    buyer = await office.buyer()
    office.abandonments = abandonments = InMemoryAbandonmentCounter()
    abandonments.available = False
    with pytest.raises(DependencyUnavailable):
        await office.reserve(buyer, event_id, {ticket: 1})
    assert await office.state(ticket) == (0, 10)
    assert await office.statuses(buyer) == []
