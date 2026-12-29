"""StockCounter over Redis (docs/spec/05-async.md, "Redis keys"). Same in both runtimes.

Redis is a filter in front of PostgreSQL, never the source of truth (CLAUDE.md, rule 4).
"""

import secrets
import uuid
from collections.abc import Awaitable, Mapping
from datetime import timedelta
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
# KEYS: stock keys, then their marker keys; ARGV: quantities, then one new marker. The marker is
# written even when the stock key is missing: a counter loaded later includes this release.
_RELEASE = """
local n = #KEYS / 2
for i = 1, n do
  redis.call('SET', KEYS[n + i], ARGV[n + 1])
  if redis.call('EXISTS', KEYS[i]) == 1 then
    redis.call('INCRBY', KEYS[i], ARGV[i])
  end
end
"""
# KEYS: stock, drift reading, marker; ARGV: available in PostgreSQL, the marker read before it,
# minimum age of a reading in ms, its TTL in s. Returns the correction, always relative: a later
# reservation or release is never overwritten. ADR 0017 explains why each branch is safe.
_CORRECT = """
local units = redis.call('GET', KEYS[1])
if not units then
  return 0
end
local gap = tonumber(ARGV[1]) - tonumber(units)
if gap <= 0 then
  if redis.call('GET', KEYS[3]) ~= ARGV[2] then
    return 0
  end
  redis.call('DEL', KEYS[2])
  if gap < 0 then
    redis.call('DECRBY', KEYS[1], -gap)
  end
  return gap
end
local clock = redis.call('TIME')
local now = clock[1] * 1000 + math.floor(clock[2] / 1000)
local seen = redis.call('HMGET', KEYS[2], 'gap', 'at')
if seen[1] and now - tonumber(seen[2]) < tonumber(ARGV[3]) then
  return 0
end
local fix = 0
if seen[1] then
  fix = math.min(gap, tonumber(seen[1]))
  redis.call('INCRBY', KEYS[1], fix)
end
if gap > fix then
  redis.call('HSET', KEYS[2], 'gap', gap - fix, 'at', now)
  redis.call('EXPIRE', KEYS[2], ARGV[4])
else
  redis.call('DEL', KEYS[2])
end
return fix
"""
_UNLOCK = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  redis.call('DEL', KEYS[1])
end
"""
_REPLIES = {1: StockReply.RESERVED, 0: StockReply.SHORT, -1: StockReply.COLD}


# A reservation or release in flight looks like missing units, but not for this long.
DRIFT_MIN_AGE = timedelta(seconds=60)
DRIFT_READING_TTL = timedelta(minutes=15)
LOCK_KEY = "lock:reconcile"
LOCK_TTL = timedelta(seconds=60)


def stock_key(ticket_type_id: uuid.UUID) -> str:
    return f"stock:{ticket_type_id}"


def marker_key(ticket_type_id: uuid.UUID) -> str:
    return f"stock_marker:{ticket_type_id}"


def drift_key(ticket_type_id: uuid.UUID) -> str:
    return f"drift:{ticket_type_id}"


def _new_token() -> str:
    """128 random bits, always made here and passed as an argument.

    Never math.random() in Lua: Redis repeats its sequence after a restart, and never a counter: it
    can come back to an earlier value. Either would make an old marker look unchanged (ADR 0017).
    """
    return secrets.token_hex(16)


class RedisStockCounter:
    def __init__(self, client: Redis, *, drift_min_age: timedelta = DRIFT_MIN_AGE) -> None:
        self._client = client
        self._drift_min_age_ms = int(drift_min_age.total_seconds() * 1000)
        self._reserve = client.register_script(_RESERVE)
        self._release = client.register_script(_RELEASE)
        self._correct = client.register_script(_CORRECT)
        self._unlock = client.register_script(_UNLOCK)

    async def initialise(self, available: Mapping[uuid.UUID, int]) -> None:
        try:
            async with self._client.pipeline(transaction=False) as pipeline:
                for ticket_type_id, units in available.items():
                    pipeline.set(stock_key(ticket_type_id), units, nx=True)
                await pipeline.execute()
        except (redis.exceptions.RedisError, OSError, TimeoutError) as exc:
            raise DependencyUnavailable(log_context={"dependency": "redis"}) from exc

    async def reserve(self, units: Mapping[uuid.UUID, int]) -> StockReply:
        keys = [stock_key(ticket_type_id) for ticket_type_id in units]
        reply = await _answer(self._reserve(keys=keys, args=list(units.values())))
        return _REPLIES[int(reply[0])]

    async def release(self, units: Mapping[uuid.UUID, int]) -> None:
        keys = [key(ticket_type_id) for key in (stock_key, marker_key) for ticket_type_id in units]
        await _answer(self._release(keys=keys, args=[*units.values(), _new_token()]))

    async def marker(self, ticket_type_id: uuid.UUID) -> str:
        new = _new_token()
        # One command: creates it if missing and returns the previous value (Redis 7.0 or later).
        previous = await _answer(
            self._client.set(marker_key(ticket_type_id), new, nx=True, get=True)
        )
        return new if previous is None else str(previous.decode())

    async def correct(self, ticket_type_id: uuid.UUID, *, available: int, marker: str) -> int:
        keys = [key(ticket_type_id) for key in (stock_key, drift_key, marker_key)]
        reading_ttl_s = int(DRIFT_READING_TTL.total_seconds())
        args: list[str | int] = [available, marker, self._drift_min_age_ms, reading_ttl_s]
        return int(await _answer(self._correct(keys=keys, args=args)))

    async def lock_reconcile(self) -> str | None:
        token = _new_token()
        taken = await _answer(self._client.set(LOCK_KEY, token, nx=True, ex=LOCK_TTL))
        return token if taken else None

    async def unlock_reconcile(self, token: str) -> None:
        await _answer(self._unlock(keys=[LOCK_KEY], args=[token]))


async def _answer(command: Awaitable[Any]) -> Any:
    try:
        return await command
    except (redis.exceptions.RedisError, OSError, TimeoutError) as exc:
        raise DependencyUnavailable(log_context={"dependency": "redis"}) from exc
