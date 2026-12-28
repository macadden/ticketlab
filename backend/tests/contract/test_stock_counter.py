"""StockCounter contract: Redis (both runtimes) and the in-memory fake agree."""

import uuid
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass

import pytest

from app.adapters.redis_stock_counter import RedisStockCounter, stock_key
from app.domain.ids import new_id
from app.infrastructure.redis_client import create_redis
from app.ports.errors import DependencyUnavailable
from app.ports.stock import StockCounter, StockReply
from tests.containers import RedisServer, redis_server
from tests.factories import make_settings
from tests.fakes.stock import InMemoryStockCounter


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
        fake, down = InMemoryStockCounter(), InMemoryStockCounter()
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
    return Case(RedisStockCounter(client), RedisStockCounter(unreachable), read)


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
