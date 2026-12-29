"""AbandonmentCounter contract (S-23): Redis (both runtimes) and the in-memory fake agree."""

import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass

import pytest
from redis.asyncio import Redis

from app.adapters.redis_abandonment_counter import RedisAbandonmentCounter, abandonment_key
from app.domain.ids import new_id
from app.infrastructure.redis_client import create_redis
from app.ports.abandonment import AbandonmentCounter
from app.ports.errors import DependencyUnavailable
from tests.containers import RedisServer, redis_server
from tests.factories import make_settings
from tests.fakes.abandonment import InMemoryAbandonmentCounter
from tests.integration.lossy_proxy import lossy_proxy

WHO = "a" * 64
PENALTY_S = 30 * 60


@dataclass
class Case:
    working: AbandonmentCounter
    broken: AbandonmentCounter


@pytest.fixture(scope="module")
def redis_container() -> Iterator[RedisServer]:
    with redis_server() as server:
        yield server


@pytest.fixture
async def redis(redis_container: RedisServer) -> AsyncIterator[Redis]:
    client = create_redis(redis_container.settings)
    yield client
    await client.aclose()


@pytest.fixture(params=["in_memory", pytest.param("redis", marks=pytest.mark.integration)])
async def case(request: pytest.FixtureRequest) -> Case:
    if request.param == "in_memory":
        down = InMemoryAbandonmentCounter()
        down.available = False
        return Case(InMemoryAbandonmentCounter(), down)
    server: RedisServer = request.getfixturevalue("redis_container")
    return Case(
        RedisAbandonmentCounter(create_redis(server.settings)),
        RedisAbandonmentCounter(create_redis(make_settings("local"))),  # unreachable
    )


async def test_the_second_abandonment_blocks_for_30_minutes(case: Case) -> None:
    event_id = new_id()
    assert await case.working.cooldown_s(event_id, WHO) == 0
    await case.working.record(event_id, WHO)
    assert await case.working.cooldown_s(event_id, WHO) == 0
    await case.working.record(event_id, WHO)
    assert PENALTY_S - 5 <= await case.working.cooldown_s(event_id, WHO) <= PENALTY_S


async def test_the_count_belongs_to_one_identity_and_one_event(case: Case) -> None:
    event_id = new_id()
    for _ in range(2):
        await case.working.record(event_id, WHO)
    assert await case.working.cooldown_s(new_id(), WHO) == 0
    assert await case.working.cooldown_s(event_id, "b" * 64) == 0


async def test_an_unreachable_store_raises_dependency_unavailable(case: Case) -> None:
    for call in (case.broken.record, case.broken.cooldown_s):
        with pytest.raises(DependencyUnavailable) as caught:
            await call(new_id(), WHO)
        assert caught.value.log_context == {"dependency": "redis"}


async def _blocked(redis: Redis, *, ttl_ms: int) -> uuid.UUID:
    event_id = new_id()
    await redis.set(abandonment_key(event_id, WHO), 2, px=ttl_ms)
    return event_id


@pytest.mark.integration
async def test_the_time_left_is_rounded_up(redis: Redis) -> None:
    # A Retry-After rounded down would send the client back while it is still blocked.
    counter = RedisAbandonmentCounter(redis)
    assert await counter.cooldown_s(await _blocked(redis, ttl_ms=700), WHO) == 1
    assert await counter.cooldown_s(await _blocked(redis, ttl_ms=61_500), WHO) == 62


@pytest.mark.integration
async def test_every_increment_restarts_the_window(redis: Redis) -> None:
    counter, event_id = RedisAbandonmentCounter(redis), new_id()
    await counter.record(event_id, WHO)
    await redis.expire(abandonment_key(event_id, WHO), 10)
    await counter.record(event_id, WHO)
    assert await redis.ttl(abandonment_key(event_id, WHO)) > PENALTY_S - 5


@pytest.mark.integration
async def test_a_connection_lost_after_the_increment_leaves_a_ttl(
    redis_container: RedisServer, redis: Redis
) -> None:
    # A key without TTL would block the identity in this event forever.
    settings, event_id = redis_container.settings, new_id()
    async with lossy_proxy(settings.redis_host, settings.redis_port) as proxy:
        through = settings.model_copy(update={"redis_port": proxy.port})
        client = create_redis(through)
        counter = RedisAbandonmentCounter(client)
        await counter.record(new_id(), WHO)  # loads the script
        proxy.lose_answer_after(b"abandon:")
        with pytest.raises(DependencyUnavailable):
            await counter.record(event_id, WHO)
        assert proxy.lost.is_set()
        await client.aclose()
    key = abandonment_key(event_id, WHO)
    assert await redis.get(key) == b"1"
    assert await redis.ttl(key) > PENALTY_S - 5
