"""sweep_expired_reservations and reconcile_stock (05-async.md; ADR 0016, 0017).

The database is shared with the other tests, so each test here takes a stretch of time for itself:
sweeps run in a past that no other row reaches, and reconcile_stock sees only the events that start
after everything the earlier tests created.
"""

import asyncio
import itertools
import random
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.adapters.redis_stock_counter import RedisStockCounter
from app.infrastructure.db.unit_of_work import SqlTransactions
from app.ports.errors import DependencyUnavailable
from app.services.recovery import ReconcileResult, ReconcileStock
from tests.containers import RedisServer, redis_server
from tests.fakes.tasks import InMemoryTaskDispatcher
from tests.integration.box_office import BoxOffice, open_box_office
from tests.integration.conftest import Stack
from tests.integration.lossy_proxy import holding_proxy

_past = (datetime(2010, 1, 1, tzinfo=UTC) - timedelta(days=n) for n in itertools.count())
_future = (datetime(2090, 1, 1, tzinfo=UTC) + timedelta(days=n) for n in itertools.count())
MIN_AGE = timedelta(milliseconds=40)


@pytest.fixture
async def office(migrated_stack: Stack) -> AsyncIterator[BoxOffice]:
    async with open_box_office(migrated_stack.settings) as opened:
        yield opened


# --- Sweep ----------------------------------------------------------------------------------------


async def _overdue(office: BoxOffice, count: int, *, overdue_s: float = 61) -> list[uuid.UUID]:
    """Holds whose timers were lost, the oldest first; the office clock is left at the sweep."""
    sweep_at = next(_past)
    event_id, [ticket] = await office.event(100)
    ids = []
    for n in range(count):
        created_at = sweep_at - timedelta(minutes=10, seconds=overdue_s + count - 1 - n)
        office.clock = lambda at=created_at: at  # type: ignore[misc]
        created = await office.reserve(await office.buyer(), event_id, {ticket: 1})
        ids.append(created.reservation.id)
    office.clock = lambda: sweep_at
    office.tasks = InMemoryTaskDispatcher()
    return ids


async def test_the_sweep_sends_overdue_holds_at_once_oldest_first(office: BoxOffice) -> None:
    ids = await _overdue(office, 3)
    result = await office.sweep()
    assert (result.enqueued, result.failure) == (3, None)
    assert [(sent.args, sent.delay) for sent in office.tasks.dispatched] == [
        ((id_,), timedelta(0)) for id_ in ids
    ]
    for id_ in ids:
        assert await office.expire(id_) is True
    assert (await office.sweep()).enqueued == 0


@pytest.mark.parametrize("overdue_s", [45, 60])
async def test_the_sweep_leaves_a_hold_whose_timer_may_still_come(
    office: BoxOffice, overdue_s: int
) -> None:
    # A healthy short hold can expire 31 s late: with 30 s of margin each one would look lost.
    await _overdue(office, 1, overdue_s=overdue_s)
    assert (await office.sweep()).enqueued == 0
    assert office.tasks.dispatched == []


async def test_two_sweeps_at_once_only_repeat_messages(office: BoxOffice) -> None:
    [id_] = await _overdue(office, 1)
    # Neither changes a row, so the second one reads the same hold.
    sweeps = await asyncio.gather(office.sweep(), office.sweep())
    assert [result.enqueued for result in sweeps] == [1, 1]
    assert [await office.expire(id_), await office.expire(id_)] == [True, False]
    assert len(office.tasks.dispatched) == 2  # the second expiry does not send itself again


class _BrokerFailsAt(InMemoryTaskDispatcher):
    def __init__(self, failing: int) -> None:
        super().__init__()
        self.attempts, self._failing = 0, failing

    async def expire_reservation(self, reservation_id: uuid.UUID, *, delay: timedelta) -> None:
        self.attempts += 1
        self.available = self.attempts < self._failing
        await super().expire_reservation(reservation_id, delay=delay)


async def test_the_sweep_stops_at_the_first_broker_failure(office: BoxOffice) -> None:
    ids = await _overdue(office, 5)
    office.tasks = _BrokerFailsAt(3)
    result = await office.sweep()
    assert result.enqueued == 2
    assert isinstance(result.failure, DependencyUnavailable)
    assert office.tasks.attempts == 3  # each failed publish may take 5 s
    for id_ in ids[:2]:
        await office.expire(id_)
    office.tasks = InMemoryTaskDispatcher()
    assert (await office.sweep()).enqueued == 3
    assert [sent.args for sent in office.tasks.dispatched] == [(id_,) for id_ in ids[2:]]


# --- Reconcile ------------------------------------------------------------------------------------


async def _event(office: BoxOffice, capacity: int) -> tuple[uuid.UUID, uuid.UUID, Any]:
    """An event, its only ticket type, and reconcile_stock looking at nothing else."""
    starts_at = next(_future)
    event_id, [ticket] = await office.event(capacity, starts_at=starts_at)

    async def reconcile() -> ReconcileResult:
        return await office.reconcile(
            drift_min_age=MIN_AGE, clock=lambda: starts_at - timedelta(seconds=1)
        )

    return event_id, ticket, reconcile


async def _available(office: BoxOffice, ticket: uuid.UUID, capacity: int) -> int:
    return capacity - await office.held(ticket)


async def test_drift_is_repaired_in_both_directions(office: BoxOffice) -> None:
    event_id, ticket, reconcile = await _event(office, 10)
    await office.reserve(await office.buyer(), event_id, {ticket: 3})
    await office.redis.set(f"stock:{ticket}", 9)  # 2 too many
    [removed] = (await reconcile()).corrections
    assert (removed.ticket_type_id, removed.delta) == (ticket, -2)
    await office.redis.set(f"stock:{ticket}", 1)  # 6 hidden
    assert (await reconcile()).corrections == ()
    await asyncio.sleep(0.05)
    [added] = (await reconcile()).corrections
    assert added.delta == 6
    assert await office.state(ticket) == (3, 7)


async def test_only_published_events_that_have_not_started(office: BoxOffice) -> None:
    starts_at = next(_future)
    _, [started] = await office.event(10, starts_at=starts_at)
    _, [draft] = await office.event(10, starts_at=next(_future), status="DRAFT")
    for ticket in (started, draft):
        await office.redis.set(f"stock:{ticket}", 12)
    result = await office.reconcile(drift_min_age=MIN_AGE, clock=lambda: starts_at)
    assert result == ReconcileResult()


async def test_a_run_that_finds_the_lock_taken_does_nothing(office: BoxOffice) -> None:
    _, ticket, reconcile = await _event(office, 10)
    await office.redis.set(f"stock:{ticket}", 12)
    token = await office.stock.lock_reconcile()
    assert token is not None
    assert await reconcile() == ReconcileResult()
    await office.stock.unlock_reconcile(token)
    assert len((await reconcile()).corrections) == 1
    assert await office.redis.exists("lock:reconcile") == 0


@pytest.mark.parametrize(("units", "expected"), [(12, -2), (6, 4)], ids=["too many", "too few"])
async def test_two_runs_past_an_expired_lock_correct_once(
    office: BoxOffice, units: int, expected: int
) -> None:
    # The lock lasts 60 s and a message can come back later than that, with its first run still
    # going. Both runs have read everything before either one writes.
    _, ticket, _ = await _event(office, 10)
    await office.redis.set(f"stock:{ticket}", units)
    stock = RedisStockCounter(office.infrastructure.resources.redis, drift_min_age=MIN_AGE)
    markers = [await stock.marker(ticket) for _ in range(2)]
    if units < 10:  # an earlier run saw the shortage too
        assert await stock.correct(ticket, available=10, marker=markers[0]) == 0
        await asyncio.sleep(0.05)
    deltas = await asyncio.gather(*(stock.correct(ticket, available=10, marker=m) for m in markers))
    assert sorted(deltas) == sorted([0, expected])
    assert await office.state(ticket) == (0, 10)


@pytest.mark.parametrize("load", ["mixed", "cancellations"])
async def test_reconcile_during_reservations_and_releases(office: BoxOffice, load: str) -> None:
    # Many short bursts, each checked as soon as it ends: a later run would repair the damage of an
    # earlier one and hide it.
    capacity, clients = 1000, 8
    event_id, ticket, reconcile = await _event(office, capacity)
    for _ in range(40):
        buyers = [await office.buyer() for _ in range(clients)]
        leaving = buyers if load == "cancellations" else buyers[: clients // 2]
        held = [
            (buyer, (await office.reserve(buyer, event_id, {ticket: 3})).reservation.id)
            for buyer in leaving
        ]
        calls: list[Callable[[], Any]] = [lambda h=hold: office.cancel(*h) for hold in held]  # type: ignore[misc]
        calls += [
            lambda b=buyer: office.reserve(b, event_id, {ticket: 3})  # type: ignore[misc]
            for buyer in buyers[len(leaving) :]
        ]

        async def spread(call: Callable[[], Any]) -> Any:
            await asyncio.sleep(random.random() * 0.03)
            return await call()

        *_, one, two = await asyncio.gather(*(spread(c) for c in [*calls, reconcile, reconcile]))
        assert one.failure is two.failure is None
        # Hidden units are the error to avoid; PostgreSQL refuses the sale of any extra one.
        shown = await office.counter(ticket)
        assert shown is not None
        assert shown >= await _available(office, ticket, capacity)
    for _ in range(2):
        await asyncio.sleep(0.05)
        await reconcile()
    assert await office.counter(ticket) == await _available(office, ticket, capacity)


class _SecondRead:
    """Runs `action` between the two reads of ReconcileStock, whatever their order."""

    def __init__(self, action: Callable[[], Any]) -> None:
        self._action, self._reads = action, 0

    async def _read(self) -> None:
        self._reads += 1
        if self._reads == 2:  # the first one is the list of ticket types
            await self._action()

    def stock(self, real: RedisStockCounter) -> Any:
        hook = self

        class Stock(RedisStockCounter):
            async def marker(self, ticket_type_id: uuid.UUID) -> str:
                value = await real.marker(ticket_type_id)
                await hook._read()
                return value

        return Stock(real._client, drift_min_age=MIN_AGE)

    def transactions(self, real: SqlTransactions) -> Any:
        @asynccontextmanager
        async def transaction() -> AsyncIterator[Any]:
            async with real() as uow:
                yield uow
            await self._read()

        return transaction


async def test_a_release_between_the_marker_and_postgresql(office: BoxOffice) -> None:
    starts_at = next(_future)
    event_id, [ticket] = await office.event(10, starts_at=starts_at)
    buyer = await office.buyer()
    reservation = (await office.reserve(buyer, event_id, {ticket: 3})).reservation
    hook = _SecondRead(lambda: office.cancel(buyer, reservation.id))
    resources = office.infrastructure.resources
    async with resources.sessions() as session:
        await ReconcileStock(
            hook.transactions(SqlTransactions(session)),
            hook.stock(RedisStockCounter(resources.redis)),
            lambda: starts_at - timedelta(seconds=1),
        ).execute()
    # In the opposite order the marker is new, `available` is 7, and 3 units would be hidden.
    assert await office.state(ticket) == (0, 10)


@pytest.mark.parametrize("cut", [False, True], ids=["3 s late", "connection dropped"])
async def test_a_script_that_arrives_after_a_release_changes_nothing(
    migrated_stack: Stack, cut: bool
) -> None:
    settings = migrated_stack.settings
    async with (
        holding_proxy(settings.redis_host, settings.redis_port) as proxy,
        open_box_office(settings, redis_host="127.0.0.1", redis_port=proxy.port) as office,
    ):
        event_id, ticket, reconcile = await _event(office, 10)
        buyer = await office.buyer()
        reservation = (await office.reserve(buyer, event_id, {ticket: 3})).reservation
        await reconcile()  # loads the script, so the held message runs when it arrives
        proxy.hold(b"drift:", cut=cut)
        started = asyncio.get_running_loop().time()
        result = await reconcile()
        assert isinstance(result.failure, DependencyUnavailable)
        assert proxy.holding.is_set()
        await office.cancel(buyer, reservation.id)
        assert await office.state(ticket) == (0, 10)
        if not cut:  # the client gave up after 2 s
            await asyncio.sleep(3 - (asyncio.get_running_loop().time() - started))
        await proxy.deliver()
        assert await office.state(ticket) == (0, 10)


# --- Reconcile and a Redis restart (ADR 0017, "Release counter") ----------------------------------


@pytest.fixture(scope="module")
def own_redis() -> Any:
    with redis_server() as server:
        yield server


@pytest.fixture
async def restartable(migrated_stack: Stack, own_redis: RedisServer) -> AsyncIterator[BoxOffice]:
    fields = ("redis_host", "redis_port", "redis_password")
    changes = {name: getattr(own_redis.settings, name) for name in fields}
    async with open_box_office(migrated_stack.settings.model_copy(update=changes)) as opened:
        yield opened


async def test_a_restart_before_the_release(restartable: BoxOffice, own_redis: RedisServer) -> None:
    # A release counter reads 1, starts again after the restart and comes back to 1.
    office = restartable
    event_id, [ticket] = await office.event(8)
    first, buyer = await office.buyer(), await office.buyer()
    earlier = (await office.reserve(first, event_id, {ticket: 1})).reservation
    await office.cancel(first, earlier.id)
    held = (await office.reserve(buyer, event_id, {ticket: 3})).reservation
    marker = await office.stock.marker(ticket)
    assert await _available(office, ticket, 8) == 5
    await own_redis.restart()
    await office.cancel(buyer, held.id)
    await office.reserve(await office.buyer(), event_id, {ticket: 1})  # loads the counter: 8
    assert await office.state(ticket) == (1, 7)
    assert await office.stock.correct(ticket, available=5, marker=marker) == 0
    assert await office.state(ticket) == (1, 7)


async def test_a_restart_after_the_release(restartable: BoxOffice, own_redis: RedisServer) -> None:
    # A release counter is missing, counts 1 and is missing again: it looks unchanged.
    office = restartable
    event_id, [ticket] = await office.event(8)
    buyer = await office.buyer()
    held = (await office.reserve(buyer, event_id, {ticket: 3})).reservation
    marker = await office.stock.marker(ticket)
    assert await _available(office, ticket, 8) == 5
    await office.cancel(buyer, held.id)
    await own_redis.restart()
    await office.reserve(await office.buyer(), event_id, {ticket: 1})
    assert await office.stock.correct(ticket, available=5, marker=marker) == 0
    assert await office.state(ticket) == (1, 7)
