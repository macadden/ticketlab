"""The API and a Redis restart, with a client that never retries (05-async.md, "Redis client").

POST /auth/dev-token needs only the IP bucket, so Redis is the one dependency of these requests.
Its own Redis container: these tests restart it.
"""

import asyncio
from collections.abc import Iterator

import pytest
from httpx import AsyncClient

from app.infrastructure.container import build_infrastructure
from app.main import create_app
from tests.conftest import running_client
from tests.containers import RedisServer, redis_server

CONCURRENT = 5


@pytest.fixture
def redis() -> Iterator[RedisServer]:
    with redis_server() as server:
        yield server


async def _status(client: AsyncClient) -> int:
    response = await client.post("/api/v1/auth/dev-token", json={"email": "a@b.com", "groups": []})
    return response.status_code


async def _statuses(client: AsyncClient) -> list[int]:
    return await asyncio.gather(*(_status(client) for _ in range(CONCURRENT)))


async def test_every_pooled_connection_survives_a_restart(redis: RedisServer) -> None:
    infrastructure = build_infrastructure(redis.settings)
    app = create_app(redis.settings, infrastructure=infrastructure)
    async with running_client(app) as client:
        assert await _statuses(client) == [200] * CONCURRENT
        pool = infrastructure.resources.redis.connection_pool
        [(idle, _), *_] = [(count, tags) for count, tags in pool.get_connection_count()]
        assert idle >= 2, "the restart must find several connections already open"
        await asyncio.to_thread(redis.container.get_wrapped_container().restart)
        await asyncio.to_thread(redis.wait_ready)
        # The very first request, on a connection opened before the restart: no 503 at all. The
        # restart also emptied Redis's script cache.
        assert await _status(client) == 200
        assert await _statuses(client) == [200] * CONCURRENT


async def test_an_outage_answers_503_and_ends_by_itself(redis: RedisServer) -> None:
    container = redis.container.get_wrapped_container()
    async with running_client(create_app(redis.settings)) as client:
        assert await _statuses(client) == [200] * CONCURRENT
        await asyncio.to_thread(container.stop)
        assert await _statuses(client) == [503] * CONCURRENT
        await asyncio.to_thread(container.start)
        await asyncio.to_thread(redis.wait_ready)
        assert await _status(client) == 200
        assert await _statuses(client) == [200] * CONCURRENT
