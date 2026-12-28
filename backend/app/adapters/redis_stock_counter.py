"""StockCounter over Redis (docs/spec/05-async.md, "Redis keys"). Same in both runtimes.

Redis is a filter in front of PostgreSQL, never the source of truth (CLAUDE.md, rule 4).
"""

import uuid
from collections.abc import Mapping

import redis.exceptions
from redis.asyncio import Redis

from app.ports.errors import DependencyUnavailable


def stock_key(ticket_type_id: uuid.UUID) -> str:
    return f"stock:{ticket_type_id}"


class RedisStockCounter:
    def __init__(self, client: Redis) -> None:
        self._client = client

    async def initialise(self, available: Mapping[uuid.UUID, int]) -> None:
        try:
            async with self._client.pipeline(transaction=False) as pipeline:
                for ticket_type_id, units in available.items():
                    pipeline.set(stock_key(ticket_type_id), units, nx=True)
                await pipeline.execute()
        except (redis.exceptions.RedisError, OSError, TimeoutError) as exc:
            raise DependencyUnavailable(log_context={"dependency": "redis"}) from exc
