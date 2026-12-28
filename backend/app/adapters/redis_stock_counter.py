"""StockCounter over Redis (docs/spec/05-async.md, "Redis keys"). Same in both runtimes.

Redis is a filter in front of PostgreSQL, never the source of truth (CLAUDE.md, rule 4).
"""

import uuid
from collections.abc import Mapping
from typing import Any

import redis.exceptions
from redis.asyncio import Redis

from app.ports.errors import DependencyUnavailable
from app.ports.stock import StockReply

# KEYS: stock keys; ARGV: quantities in the same order. All or nothing (05-async.md).
_RESERVE = """
for i, key in ipairs(KEYS) do
  local units = redis.call('GET', key)
  if not units then
    return {-1, i}
  end
  if tonumber(units) < tonumber(ARGV[i]) then
    return {0, i}
  end
end
for i, key in ipairs(KEYS) do
  redis.call('DECRBY', key, ARGV[i])
end
return {1}
"""
_RELEASE = """
for i, key in ipairs(KEYS) do
  if redis.call('EXISTS', key) == 1 then
    redis.call('INCRBY', key, ARGV[i])
  end
end
"""
_REPLIES = {1: StockReply.RESERVED, 0: StockReply.SHORT, -1: StockReply.COLD}


def stock_key(ticket_type_id: uuid.UUID) -> str:
    return f"stock:{ticket_type_id}"


class RedisStockCounter:
    def __init__(self, client: Redis) -> None:
        self._client = client
        self._reserve = client.register_script(_RESERVE)
        self._release = client.register_script(_RELEASE)

    async def initialise(self, available: Mapping[uuid.UUID, int]) -> None:
        try:
            async with self._client.pipeline(transaction=False) as pipeline:
                for ticket_type_id, units in available.items():
                    pipeline.set(stock_key(ticket_type_id), units, nx=True)
                await pipeline.execute()
        except (redis.exceptions.RedisError, OSError, TimeoutError) as exc:
            raise DependencyUnavailable(log_context={"dependency": "redis"}) from exc

    async def reserve(self, units: Mapping[uuid.UUID, int]) -> StockReply:
        reply = await self._run(self._reserve, units)
        return _REPLIES[int(reply[0])]

    async def release(self, units: Mapping[uuid.UUID, int]) -> None:
        await self._run(self._release, units)

    async def _run(self, script: Any, units: Mapping[uuid.UUID, int]) -> Any:
        try:
            return await script(
                keys=[stock_key(ticket_type_id) for ticket_type_id in units],
                args=list(units.values()),
            )
        except (redis.exceptions.RedisError, OSError, TimeoutError) as exc:
            raise DependencyUnavailable(log_context={"dependency": "redis"}) from exc
