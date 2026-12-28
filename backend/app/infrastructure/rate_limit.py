"""GCRA rate limits in Redis (docs/spec/06-api.md, "Rate limits"; S-05).

One policy per row of the 06-api.md table: every route of a row shares its budget, and the identity
and IP buckets are independent keys, never a combined one. The burst equals the limit, so a caller
that was idle can make close to twice the limit in its first window (the burst plus the refill).
Fail closed: without Redis the request is refused with 503 (S-27).
"""

import math
from dataclasses import dataclass
from enum import Enum

import redis.exceptions
from redis.asyncio import Redis

from app.domain.errors import RateLimited
from app.infrastructure.errors import DependencyUnavailable

_US = 1_000_000

# KEYS[1] bucket; ARGV[1] emission interval, ARGV[2] burst tolerance, both in microseconds.
# Returns the wait in microseconds, 0 when the request is allowed. A refusal changes nothing. The
# clock is Redis's own, so API processes never disagree. TAT = theoretical arrival time.
_GCRA = """
local clock = redis.call('TIME')
local now = tonumber(clock[1]) * 1000000 + tonumber(clock[2])
local interval = tonumber(ARGV[1])
local tolerance = tonumber(ARGV[2])
local tat = math.max(tonumber(redis.call('GET', KEYS[1]) or now), now)
local wait = tat + interval - tolerance - now
if wait > 0 then
  return wait
end
local new_tat = tat + interval
redis.call('SET', KEYS[1], string.format('%.0f', new_tat),
           'PX', math.max(1, math.ceil((new_tat - now) / 1000)))
return 0
"""


@dataclass(frozen=True, slots=True)
class Quota:
    limit: int
    period_s: int


class RateLimitPolicy(Enum):
    """name in the Redis key, quota per identity, quota per IP."""

    RESERVE = ("reserve", Quota(5, 60), Quota(20, 60))
    WRITE = ("write", Quota(30, 60), Quota(60, 60))
    READ = ("read", Quota(120, 60), Quota(240, 60))
    DEV_TOKEN = ("dev_token", None, Quota(30, 60))

    def __init__(self, key: str, per_identity: Quota | None, per_ip: Quota) -> None:
        self.key = key
        self.per_identity = per_identity
        self.per_ip = per_ip


class RateLimiter:
    def __init__(self, client: Redis) -> None:
        self._script = client.register_script(_GCRA)

    async def check_ip(self, policy: RateLimitPolicy, ip_hash: str) -> None:
        """`ip_hash` is the keyed hash; the raw IP never reaches Redis (S-26)."""
        await self._check(f"rl:ip:{ip_hash}:{policy.key}", policy.per_ip, "ip")

    async def check_identity(self, policy: RateLimitPolicy, identity_hash: str) -> None:
        if policy.per_identity is None:
            raise ValueError(f"policy {policy.key} has no identity bucket")
        await self._check(f"rl:id:{identity_hash}:{policy.key}", policy.per_identity, "identity")

    async def _check(self, key: str, quota: Quota, bucket: str) -> None:
        interval = quota.period_s * _US // quota.limit
        try:
            wait_us = int(await self._script(keys=[key], args=[interval, interval * quota.limit]))
        except (redis.exceptions.RedisError, OSError, TimeoutError) as exc:
            raise DependencyUnavailable(log_context={"dependency": "redis"}) from exc
        if wait_us > 0:
            raise RateLimited(math.ceil(wait_us / _US), log_context={"bucket": bucket})
