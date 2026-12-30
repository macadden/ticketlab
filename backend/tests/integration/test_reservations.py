"""ReserveTickets and ExpireReservation over real PostgreSQL and Redis (F1 in 04-flows.md)."""

import asyncio
import uuid
from collections.abc import AsyncIterator, Mapping
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select, text

from app.domain.audit import ActorType, AuditAction, Outcome
from app.domain.errors import (
    EventNotOnSale,
    IdempotencyKeyReused,
    ReservationAlreadyActive,
    StockUnavailable,
    TicketLimitExceeded,
)
from app.domain.reservations import ReservationStatus
from app.infrastructure.db.models import ReservationRow, TicketTypeRow
from app.infrastructure.db.unit_of_work import SqlTransactions
from app.ports.errors import CommitOutcomeUnknown, DependencyUnavailable
from app.ports.stock import StockCounter, StockReply
from tests.integration.box_office import LATER, BoxOffice, now, open_box_office
from tests.integration.conftest import Stack
from tests.integration.lossy_proxy import LossyProxy, lossy_proxy

HELD, EXPIRED = ReservationStatus.HELD, ReservationStatus.EXPIRED


@pytest.fixture
async def office(migrated_stack: Stack) -> AsyncIterator[BoxOffice]:
    async with open_box_office(migrated_stack.settings) as opened:
        yield opened


@pytest.fixture
async def flaky_db(migrated_stack: Stack) -> AsyncIterator[tuple[BoxOffice, LossyProxy]]:
    settings = migrated_stack.settings
    async with (
        lossy_proxy(settings.db_host, settings.db_port) as proxy,
        open_box_office(settings, db_host="127.0.0.1", db_port=proxy.port) as opened,
    ):
        yield opened, proxy


class _Stock:
    """The real counter; `release` can be made to fail as if Redis were down, and is counted."""

    def __init__(self, real: StockCounter, *, release_fails: bool = False) -> None:
        self._real, self._release_fails = real, release_fails
        self.releases = 0

    async def initialise(self, available: Mapping[uuid.UUID, int]) -> None:
        await self._real.initialise(available)

    async def reserve(self, units: Mapping[uuid.UUID, int]) -> StockReply:
        return await self._real.reserve(units)

    async def release(self, units: Mapping[uuid.UUID, int]) -> None:
        self.releases += 1
        if self._release_fails:
            raise DependencyUnavailable(log_context={"dependency": "redis"})
        await self._real.release(units)


# --- Concurrency ----------------------------------------------------------------------------------


async def test_the_same_key_twice_at_once(office: BoxOffice) -> None:
    event_id, [ticket] = await office.event(10)
    buyer = await office.buyer()
    results = await asyncio.gather(
        *(office.reserve(buyer, event_id, {ticket: 2}, key="same") for _ in range(2))
    )
    assert sorted(r.replayed for r in results) == [False, True]
    assert results[0].reservation.id == results[1].reservation.id
    assert await office.state(ticket) == (2, 8)
    assert await office.statuses(buyer) == [HELD]
    assert len(office.audit.of(AuditAction.RESERVATION_CREATED)) == 1
    assert len(office.audit.of(AuditAction.RESERVATION_REPLAYED)) == 1


async def test_a_duplicate_waiting_for_the_first_one_is_a_replay(office: BoxOffice) -> None:
    # Deterministic version: the second request has already passed the first lookup of the key.
    event_id, [ticket] = await office.event(10)
    buyer = await office.buyer()
    async with office.engine.connect() as holder:
        await holder.execute(
            select(TicketTypeRow.id).where(TicketTypeRow.id == ticket).with_for_update()
        )
        first = asyncio.create_task(office.reserve(buyer, event_id, {ticket: 2}, key="same"))
        await office.wait_for_lock_waiters(1, "UPDATE ticket_types%")
        second = asyncio.create_task(office.reserve(buyer, event_id, {ticket: 2}, key="same"))
        await office.wait_for_lock_waiters(1, "%pg_advisory_xact_lock%")
        await holder.rollback()
        results = await asyncio.gather(first, second)
    assert [r.replayed for r in results] == [False, True]
    assert await office.state(ticket) == (2, 8)


async def test_the_same_key_on_two_events_at_once(office: BoxOffice) -> None:
    (one, [ticket_one]), (two, [ticket_two]) = await office.event(5), await office.event(5)
    buyer = await office.buyer()
    results = await asyncio.gather(
        office.reserve(buyer, one, {ticket_one: 1}, key="same"),
        office.reserve(buyer, two, {ticket_two: 1}, key="same"),
        return_exceptions=True,
    )
    assert sorted(type(r).__name__ for r in results) == [
        "IdempotencyKeyReused",
        "ReservationDetails",
    ]
    assert len(await office.statuses(buyer)) == 1
    # The refused one gave its units back; which one won does not matter.
    states = sorted([await office.state(ticket_one), await office.state(ticket_two)])
    assert states == [(0, 5), (1, 4)]


async def test_two_accounts_of_one_identity_share_the_limit(office: BoxOffice) -> None:
    # S-22: the limit counts per identity_hash, whatever account asks.
    event_id, [ticket] = await office.event(100)
    ana = await office.buyer()
    clone = await office.buyer(identity=ana.identity_hash, issuer="urn:other")
    async with office.engine.connect() as holder:
        # Both are inside their transactions before either can finish.
        await holder.execute(
            select(TicketTypeRow.id).where(TicketTypeRow.id == ticket).with_for_update()
        )
        first = asyncio.create_task(office.reserve(ana, event_id, {ticket: 4}))
        await office.wait_for_lock_waiters(1, "UPDATE ticket_types%")
        second = asyncio.create_task(office.reserve(clone, event_id, {ticket: 4}))
        await office.wait_for_counter(ticket, 92)
        await asyncio.sleep(0.3)  # past its limit check, if nothing made it wait
        await holder.rollback()
        results = await asyncio.gather(first, second, return_exceptions=True)
    assert [type(r).__name__ for r in results] == ["ReservationDetails", "TicketLimitExceeded"]
    assert await office.state(ticket) == (4, 96)


async def test_opposite_item_orders_do_not_deadlock(office: BoxOffice) -> None:
    event_id, [a, b] = await office.event(10, 10)
    ana, beto = await office.buyer(), await office.buyer()
    async with office.engine.connect() as holder:
        # Both buyers queue behind these locks. Without the ticket_type_id order Ana waits for A
        # and Beto for B, and once released each needs the row the other just got: 40P01.
        await holder.execute(
            select(TicketTypeRow.id).where(TicketTypeRow.id.in_([a, b])).with_for_update()
        )
        first = asyncio.create_task(office.reserve(ana, event_id, {a: 1, b: 2}))
        await office.wait_for_lock_waiters(1, "UPDATE ticket_types%")
        second = asyncio.create_task(office.reserve(beto, event_id, {b: 2, a: 1}))
        await office.wait_for_lock_waiters(2, "UPDATE ticket_types%")
        await holder.rollback()
        results = await asyncio.gather(first, second, return_exceptions=True)
    assert [type(r).__name__ for r in results] == ["ReservationDetails"] * 2
    assert (await office.state(a), await office.state(b)) == ((2, 8), (4, 6))


@pytest.mark.scenario
async def test_expire_vs_reserve(office: BoxOffice) -> None:
    event_id, [ticket] = await office.event(10)
    buyer = await office.buyer()
    old = (await office.reserve(buyer, event_id, {ticket: 2})).reservation
    async with office.infrastructure.resources.sessions() as session:
        async with SqlTransactions(session)() as expiry:
            held = await expiry.reservations.get_for_update(old.id)
            assert held is not None
            held.expire()
            await expiry.reservations.save_status(held)
            new = asyncio.create_task(office.reserve(buyer, event_id, {ticket: 3}))
            await office.wait_for_lock_waiters(1, "%reservations%")
            # Needs the ticket type: a deadlock if the reservation had already locked it.
            await expiry.events.release_units(ticket, 2)
    created = await new
    assert await office.held(ticket) == 3
    assert await office.statuses(buyer) == [EXPIRED, HELD]
    assert created.reservation.units == 3


# --- Refusals inside the transaction --------------------------------------------------------------


async def test_every_definite_refusal_gives_the_units_back(office: BoxOffice) -> None:
    event_id, [ticket] = await office.event(10)
    buyer = await office.buyer()
    await office.reserve(buyer, event_id, {ticket: 2}, key="first")
    with pytest.raises(ReservationAlreadyActive):
        await office.reserve(buyer, event_id, {ticket: 1})
    with pytest.raises(IdempotencyKeyReused):
        await office.reserve(buyer, event_id, {ticket: 1}, key="first")
    clone = await office.buyer(identity=buyer.identity_hash, issuer="urn:other")
    with pytest.raises(TicketLimitExceeded) as caught:
        await office.reserve(clone, event_id, {ticket: 5})
    # The refusal says which event was targeted (S-05, S-16).
    assert caught.value.log_context == {"resource_type": "event", "resource_id": str(event_id)}
    assert await office.state(ticket) == (2, 8)


async def test_only_active_units_of_the_same_event_count_for_the_limit(office: BoxOffice) -> None:
    (event_id, [ticket]), (other, [other_ticket]) = await office.event(20), await office.event(20)
    buyer = await office.buyer()
    await office.reserve(buyer, other, {other_ticket: 6})
    expired = (await office.reserve(buyer, event_id, {ticket: 6})).reservation
    office.clock = lambda: expired.expires_at
    await office.expire(expired.id)
    await office.reserve(buyer, event_id, {ticket: 6})
    assert await office.statuses(buyer) == [HELD, EXPIRED, HELD]


async def test_all_or_nothing_across_ticket_types(office: BoxOffice) -> None:
    event_id, [plenty, scarce] = await office.event(10, 1)
    buyer = await office.buyer()
    with pytest.raises(StockUnavailable):  # Redis
        await office.reserve(buyer, event_id, {plenty: 2, scarce: 2})
    await office.redis.set(f"stock:{scarce}", 50)
    with pytest.raises(StockUnavailable):  # PostgreSQL, after holding the first type
        await office.reserve(buyer, event_id, {plenty: 2, scarce: 2})
    assert (await office.state(plenty), await office.state(scarce)) == ((0, 10), (0, 50))


async def test_the_sale_can_close_while_the_request_waits(office: BoxOffice) -> None:
    starts_at = now() + LATER
    event_id, [ticket] = await office.event(10, starts_at=starts_at)
    times = iter([starts_at - timedelta(seconds=1), starts_at])
    office.clock = lambda: next(times)
    with pytest.raises(EventNotOnSale):
        await office.reserve(await office.buyer(), event_id, {ticket: 1})
    assert await office.state(ticket) == (0, 10)


async def test_the_hold_never_outlives_the_start_of_the_event(office: BoxOffice) -> None:
    starts_at = now() + timedelta(minutes=3)
    event_id, [ticket] = await office.event(10, starts_at=starts_at)
    created = await office.reserve(await office.buyer(), event_id, {ticket: 1})
    assert created.reservation.expires_at == starts_at
    [sent] = office.tasks.dispatched
    assert sent.args == (created.reservation.id,)
    assert timedelta(minutes=2, seconds=50) < sent.delay <= timedelta(minutes=3)


async def test_a_failed_release_keeps_the_original_answer(office: BoxOffice) -> None:
    event_id, [ticket] = await office.event(10)
    buyer = await office.buyer()
    await office.reserve(buyer, event_id, {ticket: 1})
    office.stock = _Stock(office.stock, release_fails=True)
    with pytest.raises(ReservationAlreadyActive):
        await office.reserve(buyer, event_id, {ticket: 1})
    [absorbed] = office.failures.errors
    assert absorbed.log_context == {"dependency": "redis"}


async def test_a_statement_timeout_is_a_definite_failure(office: BoxOffice) -> None:
    # 57014 while waiting for a lock: COMMIT was never sent, so nothing can be stored.
    event_id, [ticket] = await office.event(10)
    buyer = await office.buyer()
    stock = office.stock = _Stock(office.stock)
    async with office.engine.connect() as holder:
        await holder.execute(
            select(TicketTypeRow.id).where(TicketTypeRow.id == ticket).with_for_update()
        )
        with pytest.raises(DependencyUnavailable) as caught:
            await office.reserve(buyer, event_id, {ticket: 3})
        await holder.rollback()
    assert type(caught.value) is DependencyUnavailable  # not CommitOutcomeUnknown
    assert getattr(caught.value.__cause__.orig, "sqlstate", None) == "57014"  # type: ignore[union-attr]
    assert (stock.releases, office.audit.events) == (1, [])
    assert await office.state(ticket) == (0, 10)
    assert await office.statuses(buyer) == []


# --- Redis ----------------------------------------------------------------------------------------


async def test_a_cold_counter_is_loaded_from_postgresql(office: BoxOffice) -> None:
    event_id, [first, second] = await office.event(10, 4, counters=False)
    await office.reserve(await office.buyer(), event_id, {first: 3})
    await office.redis.delete(f"stock:{first}")
    await office.reserve(await office.buyer(), event_id, {first: 1, second: 1})
    assert (await office.state(first), await office.state(second)) == ((4, 6), (1, 3))


async def test_a_lost_redis_answer_takes_the_units_once(migrated_stack: Stack) -> None:
    settings = migrated_stack.settings
    async with (
        lossy_proxy(settings.redis_host, settings.redis_port) as proxy,
        open_box_office(settings, redis_host="127.0.0.1", redis_port=proxy.port) as office,
    ):
        event_id, [ticket] = await office.event(10)
        # Loads the script on the server, so the next call runs it at once.
        await office.reserve(await office.buyer(), event_id, {ticket: 1})
        buyer = await office.buyer()
        proxy.lose_answer_after(b"stock:")
        with pytest.raises(DependencyUnavailable):
            await office.reserve(buyer, event_id, {ticket: 2})
        assert proxy.lost.is_set()
        # Decremented once: not repeated, and not given back, because the outcome is unknown.
        assert await office.state(ticket) == (1, 7)
        assert await office.statuses(buyer) == []


# --- COMMIT ---------------------------------------------------------------------------------------

_LAST_WRITE = b"INSERT INTO reservation_items"


async def test_a_lost_commit_answer_is_an_unknown_outcome(
    flaky_db: tuple[BoxOffice, LossyProxy],
) -> None:
    office, proxy = flaky_db
    event_id, [ticket] = await office.event(10)
    buyer = await office.buyer()
    stock = office.stock = _Stock(office.stock)
    proxy.lose_answer_after(_LAST_WRITE, b"COMMIT")
    with pytest.raises(CommitOutcomeUnknown) as caught:
        await office.reserve(buyer, event_id, {ticket: 2}, key="again")
    assert (caught.value.http_status, caught.value.code) == (503, "service_unavailable")
    # It was stored, so giving the units back would show stock that does not exist.
    assert await office.state(ticket) == (2, 8)
    assert (stock.releases, office.tasks.dispatched) == (0, [])
    [audited] = office.audit.events
    assert (audited.event, audited.outcome) == (
        AuditAction.COMMIT_OUTCOME_UNKNOWN,
        Outcome.UNKNOWN,
    )
    # The client retries with the same key. No timer is sent: the sweep finds the hold.
    again = await office.reserve(buyer, event_id, {ticket: 2}, key="again")
    assert again.replayed and again.reservation.status is HELD
    assert await office.state(ticket) == (2, 8)
    assert office.tasks.dispatched == []


async def test_a_connection_lost_before_commit_is_a_definite_failure(
    flaky_db: tuple[BoxOffice, LossyProxy],
) -> None:
    office, proxy = flaky_db
    event_id, [ticket] = await office.event(10)
    buyer = await office.buyer()
    stock = office.stock = _Stock(office.stock)
    proxy.lose_answer_after(_LAST_WRITE)
    with pytest.raises(DependencyUnavailable) as caught:
        await office.reserve(buyer, event_id, {ticket: 2})
    assert type(caught.value) is DependencyUnavailable
    assert (stock.releases, office.audit.events) == (1, [])
    assert await office.state(ticket) == (0, 10)
    assert await office.statuses(buyer) == []


async def test_a_cancellation_during_commit_keeps_the_units(
    flaky_db: tuple[BoxOffice, LossyProxy],
) -> None:
    office, proxy = flaky_db
    event_id, [ticket] = await office.event(10)
    buyer = await office.buyer()
    stock = office.stock = _Stock(office.stock)
    proxy.lose_answer_after(_LAST_WRITE, b"COMMIT", cut=False)
    request = asyncio.create_task(office.reserve(buyer, event_id, {ticket: 2}))
    async with asyncio.timeout(10):
        await proxy.lost.wait()
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    assert stock.releases == 0
    assert await office.state(ticket) == (2, 8)


async def test_a_cancellation_before_commit_gives_the_units_back(office: BoxOffice) -> None:
    event_id, [ticket] = await office.event(10)
    async with office.engine.connect() as holder:
        await holder.execute(
            select(TicketTypeRow.id).where(TicketTypeRow.id == ticket).with_for_update()
        )
        request = asyncio.create_task(office.reserve(await office.buyer(), event_id, {ticket: 2}))
        await office.wait_for_lock_waiters(1, "UPDATE ticket_types%")
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        await holder.rollback()
    assert await office.state(ticket) == (0, 10)
    assert office.audit.events == []


# --- Broker ---------------------------------------------------------------------------------------


async def test_a_broker_down_after_the_commit_still_answers(office: BoxOffice) -> None:
    event_id, [ticket] = await office.event(10)
    buyer = await office.buyer()
    office.tasks.available = False
    created = await office.reserve(buyer, event_id, {ticket: 2})
    assert not created.replayed
    assert await office.state(ticket) == (2, 8)
    [absorbed] = office.failures.errors
    assert absorbed.log_context == {"dependency": "rabbitmq"}
    assert len(office.audit.of(AuditAction.RESERVATION_CREATED)) == 1


class _StuckTasks:
    """A broker that does not answer until it is told to."""

    def __init__(self) -> None:
        self.waiting, self.answer = asyncio.Event(), asyncio.Event()

    async def expire_reservation(self, reservation_id: uuid.UUID, *, delay: timedelta) -> None:
        self.waiting.set()
        await self.answer.wait()


async def _assert_nothing_is_held(office: BoxOffice, reservation_id: uuid.UUID | None) -> None:
    pool: Any = office.infrastructure.resources.engine.pool
    assert pool.checkedout() == 0
    assert await office.advisory_locks() == 0
    rows = select(ReservationRow.id).where(ReservationRow.id == reservation_id)
    async with office.engine.connect() as db:
        await db.execute(rows.with_for_update(nowait=True))


async def test_a_slow_broker_holds_no_connection_and_no_lock(office: BoxOffice) -> None:
    event_id, [ticket] = await office.event(10)
    buyer = await office.buyer()
    tasks = office.tasks = _StuckTasks()
    async with asyncio.timeout(10):
        request = asyncio.create_task(office.reserve(buyer, event_id, {ticket: 2}))
        await tasks.waiting.wait()
        async with office.engine.connect() as db:
            query = text("SELECT id FROM reservations WHERE buyer_id = :id")
            reservation_id = (await db.scalars(query, {"id": buyer.id})).one()
        await _assert_nothing_is_held(office, reservation_id)
        tasks.answer.set()
        await request
        # The same when expire_reservation runs early and has to enqueue itself again.
        tasks.waiting.clear()
        tasks.answer.clear()
        early = asyncio.create_task(office.expire(reservation_id))
        await tasks.waiting.wait()
        await _assert_nothing_is_held(office, reservation_id)
        tasks.answer.set()
        assert await early is False


# --- Expiry ---------------------------------------------------------------------------------------


async def test_expiry_runs_early_then_on_time_then_twice(office: BoxOffice) -> None:
    event_id, [ticket] = await office.event(10)
    buyer = await office.buyer()
    reservation = (await office.reserve(buyer, event_id, {ticket: 2})).reservation
    office.tasks.dispatched.clear()

    office.clock = lambda: reservation.expires_at - timedelta(seconds=7)
    assert await office.expire(reservation.id) is False
    assert (await office.state(ticket), await office.statuses(buyer)) == ((2, 8), [HELD])
    [sent] = office.tasks.dispatched
    assert (sent.args, sent.delay) == ((reservation.id,), timedelta(seconds=7))

    office.clock = lambda: reservation.expires_at
    assert await office.expire(reservation.id) is True
    assert await office.expire(reservation.id) is False
    assert (await office.state(ticket), await office.statuses(buyer)) == ((0, 10), [EXPIRED])
    assert len(office.tasks.dispatched) == 1
    [audited] = office.audit.of(AuditAction.RESERVATION_EXPIRED)
    assert (audited.actor_type, audited.resource_id) == (ActorType.SYSTEM, reservation.id)
    [event] = await office.expired_events(reservation.id)
    assert event.payload == {"reservation_id": str(reservation.id), "buyer_id": str(buyer.id)}


async def test_two_expiries_at_once_release_once(office: BoxOffice) -> None:
    event_id, [ticket] = await office.event(10)
    reservation = (await office.reserve(await office.buyer(), event_id, {ticket: 2})).reservation
    office.clock = lambda: reservation.expires_at
    results = await asyncio.gather(*(office.expire(reservation.id) for _ in range(2)))
    assert sorted(results) == [False, True]
    assert await office.state(ticket) == (0, 10)


async def test_two_expiries_that_really_overlap_release_once(office: BoxOffice) -> None:
    # After a long RabbitMQ alarm a message comes back while its first run is still going.
    event_id, [ticket] = await office.event(10)
    reservation = (await office.reserve(await office.buyer(), event_id, {ticket: 2})).reservation
    office.clock = lambda: reservation.expires_at
    async with office.engine.connect() as holder:
        await holder.execute(
            text("SELECT 1 FROM reservations WHERE id = :id FOR UPDATE"), {"id": reservation.id}
        )
        runs = [asyncio.create_task(office.expire(reservation.id)) for _ in range(2)]
        # Any statement: without its lock an expiry would wait later, at its UPDATE, and then the
        # assertions below fail, not this line.
        await office.wait_for_lock_waiters(2, "%reservations%")
        await holder.rollback()
    assert sorted(await asyncio.gather(*runs)) == [False, True]
    assert await office.state(ticket) == (0, 10)
    assert len(await office.expired_events(reservation.id)) == 1


async def test_an_early_expiry_with_the_broker_down_is_retried(office: BoxOffice) -> None:
    event_id, [ticket] = await office.event(10)
    created = await office.reserve(await office.buyer(), event_id, {ticket: 2})
    office.tasks.available = False
    with pytest.raises(DependencyUnavailable):  # Celery retries on it
        await office.expire(created.reservation.id)
    assert await office.state(ticket) == (2, 8)


async def test_redis_failing_after_an_expiry_does_not_fail_it(office: BoxOffice) -> None:
    event_id, [ticket] = await office.event(10)
    reservation = (await office.reserve(await office.buyer(), event_id, {ticket: 2})).reservation
    office.clock = lambda: reservation.expires_at
    office.stock = _Stock(office.stock, release_fails=True)
    assert await office.expire(reservation.id) is True
    [absorbed] = office.failures.errors
    assert absorbed.log_context == {"dependency": "redis"}
    assert await office.state(ticket) == (0, 8)  # low until reconcile_stock
    assert len(office.audit.of(AuditAction.RESERVATION_EXPIRED)) == 1


async def test_a_lost_commit_answer_in_an_expiry(
    flaky_db: tuple[BoxOffice, LossyProxy],
) -> None:
    # Accepted (11-security.md): the rerun finds it EXPIRED and does nothing. The abandonment is
    # not counted, and reconcile_stock repairs the units later.
    office, proxy = flaky_db
    event_id, [ticket] = await office.event(10)
    reservation = (await office.reserve(await office.buyer(), event_id, {ticket: 2})).reservation
    office.clock = lambda: reservation.expires_at
    proxy.lose_answer_after(b"INSERT INTO outbox_events", b"COMMIT")
    with pytest.raises(CommitOutcomeUnknown):
        await office.expire(reservation.id)
    assert await office.expire(reservation.id) is False
    assert await office.state(ticket) == (0, 8)
    assert office.audit.of(AuditAction.RESERVATION_EXPIRED) == []
    assert len(await office.expired_events(reservation.id)) == 1  # the durable record
