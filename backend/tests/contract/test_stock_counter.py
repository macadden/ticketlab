"""StockCounter contract: Redis (both runtimes) and the in-memory fake agree."""

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from datetime import timedelta

import pytest

from app.adapters.redis_stock_counter import (
    RedisStockCounter,
    drift_key,
    marker_key,
    stock_key,
)
from app.domain.ids import new_id
from app.infrastructure.redis_client import create_redis
from app.ports.errors import DependencyUnavailable
from app.ports.stock import StockCounter, StockReply
from tests.containers import RedisServer, redis_server
from tests.factories import make_settings
from tests.fakes.stock import InMemoryStockCounter

MIN_AGE = timedelta(milliseconds=300)


@dataclass
class Case:
    working: StockCounter
    broken: StockCounter
    units: Callable[[uuid.UUID], Awaitable[int | None]]


@pytest.fixture(scope="module")
def redis_container() -> Iterator[RedisServer]:
    with redis_server() as server:
        yield server


@pytest.fixture(params=["in_memory", pytest.param("redis", marks=pytest.mark.integration)])
async def case(request: pytest.FixtureRequest) -> Case:
    if request.param == "in_memory":
        fake, down = InMemoryStockCounter(drift_min_age=MIN_AGE), InMemoryStockCounter()
        down.available = False

        async def stored(ticket_type_id: uuid.UUID) -> int | None:
            return fake.units.get(ticket_type_id)

        return Case(fake, down, stored)
    server: RedisServer = request.getfixturevalue("redis_container")
    client = create_redis(server.settings)

    async def read(ticket_type_id: uuid.UUID) -> int | None:
        value = await client.get(stock_key(ticket_type_id))
        return None if value is None else int(value)

    unreachable = create_redis(make_settings("local"))
    working = RedisStockCounter(client, drift_min_age=MIN_AGE)
    return Case(working, RedisStockCounter(unreachable), read)


async def test_every_missing_counter_is_set(case: Case) -> None:
    first, second = new_id(), new_id()
    await case.working.initialise({first: 100, second: 5})
    assert (await case.units(first), await case.units(second)) == (100, 5)


async def test_an_existing_counter_is_never_overwritten(case: Case) -> None:
    # A reservation can load and decrement the counter before publish gets to it.
    loaded, missing = new_id(), new_id()
    await case.working.initialise({loaded: 98})
    await case.working.initialise({loaded: 100, missing: 7})
    assert (await case.units(loaded), await case.units(missing)) == (98, 7)


async def test_reserve_takes_every_ticket_type_or_none(case: Case) -> None:
    first, second, missing = new_id(), new_id(), new_id()
    await case.working.initialise({first: 5, second: 2})
    assert await case.working.reserve({first: 3, second: 2}) is StockReply.RESERVED
    assert (await case.units(first), await case.units(second)) == (2, 0)
    assert await case.working.reserve({first: 1, second: 1}) is StockReply.SHORT
    assert await case.working.reserve({first: 1, missing: 1}) is StockReply.COLD
    assert (await case.units(first), await case.units(second)) == (2, 0)
    assert await case.units(missing) is None


async def test_release_never_creates_a_counter(case: Case) -> None:
    # Created with the released units only, it would hide the rest of the stock.
    known, missing = new_id(), new_id()
    await case.working.initialise({known: 5})
    await case.working.release({known: 2, missing: 2})
    assert (await case.units(known), await case.units(missing)) == (7, None)


async def test_an_unreachable_store_raises_dependency_unavailable(case: Case) -> None:
    units = {new_id(): 1}
    for call in (case.broken.initialise, case.broken.reserve, case.broken.release):
        with pytest.raises(DependencyUnavailable) as caught:
            await call(units)
        assert caught.value.log_context == {"dependency": "redis"}


# --- reconcile_stock (ADR 0017) -------------------------------------------------------------------


async def _correct(stock: StockCounter, ticket: uuid.UUID, available: int) -> int:
    return await stock.correct(ticket, available=available, marker=await stock.marker(ticket))


async def test_too_many_units_are_removed_at_once(case: Case) -> None:
    ticket = new_id()
    await case.working.initialise({ticket: 12})
    assert await _correct(case.working, ticket, 7) == -5
    assert await case.units(ticket) == 7


async def test_missing_units_need_two_readings_far_enough_apart(case: Case) -> None:
    ticket = new_id()
    await case.working.initialise({ticket: 5})
    assert await _correct(case.working, ticket, 10) == 0  # it may be work in flight
    assert await _correct(case.working, ticket, 10) == 0  # too soon: the first reading stays
    await asyncio.sleep(MIN_AGE.total_seconds() * 1.5)
    assert await _correct(case.working, ticket, 10) == 5
    assert await case.units(ticket) == 10


async def test_only_what_both_readings_miss_is_added(case: Case) -> None:
    ticket = new_id()
    await case.working.initialise({ticket: 5})
    await _correct(case.working, ticket, 10)  # 5 missing
    await asyncio.sleep(MIN_AGE.total_seconds() * 1.5)
    assert await _correct(case.working, ticket, 13) == 5  # 8 missing: 3 of them are new
    # A repaired gap is not counted again: 3 is a first reading, with the time of now.
    assert await _correct(case.working, ticket, 13) == 0
    await asyncio.sleep(MIN_AGE.total_seconds() * 1.5)
    assert await _correct(case.working, ticket, 15) == 3  # 5 missing: 2 of them are new
    assert await case.units(ticket) == 13


async def test_an_exact_counter_forgets_the_reading(case: Case) -> None:
    ticket = new_id()
    await case.working.initialise({ticket: 5})
    await _correct(case.working, ticket, 8)
    await case.working.release({ticket: 3})  # it was in flight
    assert await _correct(case.working, ticket, 8) == 0
    await asyncio.sleep(MIN_AGE.total_seconds() * 1.5)
    assert await _correct(case.working, ticket, 11) == 0  # a first reading again
    assert await case.units(ticket) == 8


async def test_a_release_makes_an_old_marker_useless(case: Case) -> None:
    ticket, cold = new_id(), new_id()
    await case.working.initialise({ticket: 7})
    marker, cold_marker = await case.working.marker(ticket), await case.working.marker(cold)
    assert await case.working.marker(ticket) == marker
    await case.working.release({ticket: 3, cold: 3})  # `cold` has no counter yet
    assert await case.working.correct(ticket, available=7, marker=marker) == 0
    await case.working.initialise({cold: 10})
    assert await case.working.correct(cold, available=7, marker=cold_marker) == 0
    assert (await case.units(ticket), await case.units(cold)) == (10, 10)


async def test_a_changed_marker_keeps_the_reading(case: Case) -> None:
    ticket = new_id()
    await case.working.initialise({ticket: 5})
    await _correct(case.working, ticket, 8)
    old = await case.working.marker(ticket)
    await case.working.release({ticket: 1})
    assert await case.working.correct(ticket, available=6, marker=old) == 0  # looks exact
    await asyncio.sleep(MIN_AGE.total_seconds() * 1.5)
    assert await _correct(case.working, ticket, 9) == 3


async def test_a_missing_counter_is_not_created(case: Case) -> None:
    ticket = new_id()
    assert await _correct(case.working, ticket, 7) == 0
    assert await case.units(ticket) is None


async def test_only_the_owner_releases_the_reconcile_lock(case: Case) -> None:
    token = await case.working.lock_reconcile()
    assert token is not None
    assert await case.working.lock_reconcile() is None
    await case.working.unlock_reconcile("somebody else")
    assert await case.working.lock_reconcile() is None
    await case.working.unlock_reconcile(token)
    again = await case.working.lock_reconcile()
    assert again not in (None, token)
    assert again is not None
    await case.working.unlock_reconcile(again)


async def test_reconcile_calls_raise_dependency_unavailable(case: Case) -> None:
    for call in (
        case.broken.marker(new_id()),
        case.broken.correct(new_id(), available=1, marker="m"),
        case.broken.lock_reconcile(),
        case.broken.unlock_reconcile("t"),
    ):
        with pytest.raises(DependencyUnavailable) as caught:
            await call
        assert caught.value.log_context == {"dependency": "redis"}


@pytest.mark.integration
async def test_the_expiry_of_the_reconcile_keys(redis_container: RedisServer) -> None:
    client = create_redis(redis_container.settings)
    stock, ticket = RedisStockCounter(client), new_id()
    await stock.initialise({ticket: 5})
    await _correct(stock, ticket, 8)
    await stock.release({ticket: 1})
    token = await stock.lock_reconcile()
    assert token is not None
    assert 55 <= await client.ttl("lock:reconcile") <= 60  # a dead run cannot keep it
    assert 890 <= await client.ttl(drift_key(ticket)) <= 900
    # It must outlive any run that read it.
    assert await client.ttl(marker_key(ticket)) == -1
    await stock.unlock_reconcile(token)
    await client.aclose()
