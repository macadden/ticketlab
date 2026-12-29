"""AbandonmentCounter over Redis (docs/spec/05-async.md, "Redis keys"; S-23).

The same adapter in both runtimes.
"""

import uuid
from collections.abc import Awaitable
from typing import Any

import redis.exceptions
from redis.asyncio import Redis

from app.domain.reservations import ABANDONMENT_PENALTY, ABANDONMENTS_TO_BLOCK
from app.ports.errors import DependencyUnavailable

# One script: with two commands, a failure in between would leave a key without TTL, which blocks
# the identity forever.
_RECORD = """
redis.call('INCR', KEYS[1])
redis.call('EXPIRE', KEYS[1], ARGV[1])
"""
_READ = """
return {redis.call('GET', KEYS[1]) or 0, redis.call('PTTL', KEYS[1])}
"""


def abandonment_key(event_id: uuid.UUID, identity_hash: str) -> str:
    return f"abandon:{event_id}:{identity_hash}"


class RedisAbandonmentCounter:
    def __init__(self, client: Redis) -> None:
        self._record = client.register_script(_RECORD)
        self._read = client.register_script(_READ)

    async def record(self, event_id: uuid.UUID, identity_hash: str) -> None:
        window_s = int(ABANDONMENT_PENALTY.total_seconds())
        await _answer(
            self._record(keys=[abandonment_key(event_id, identity_hash)], args=[window_s])
        )

    async def cooldown_s(self, event_id: uuid.UUID, identity_hash: str) -> int:
        count, ttl_ms = await _answer(self._read(keys=[abandonment_key(event_id, identity_hash)]))
        if int(count) < ABANDONMENTS_TO_BLOCK:
            return 0
        # Rounded up, and at least 1: the key still exists, so the identity is still blocked.
        return max(1, -(-int(ttl_ms) // 1000))


async def _answer(command: Awaitable[Any]) -> Any:
    try:
        return await command
    except (redis.exceptions.RedisError, OSError, TimeoutError) as exc:
        raise DependencyUnavailable(log_context={"dependency": "redis"}) from exc
