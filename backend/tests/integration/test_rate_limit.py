"""GCRA buckets in real Redis (S-05; docs/spec/06-api.md, "Rate limits").

A bucket refills while a test runs, so no test may assume that request number N is refused: on a
slow machine it is not. `Budget` counts what was allowed and compares it with what the limit allows
in the time that really passed. The limits are written here, not read from RateLimitPolicy.
"""

import asyncio
import secrets
import time
from collections.abc import AsyncIterator, Awaitable, Callable

import pytest
from httpx import Response
from redis.asyncio import Redis

from app.domain.audit import AuditAction
from app.domain.errors import RateLimited
from app.infrastructure.rate_limit import RateLimiter, RateLimitPolicy
from app.infrastructure.redis_client import create_redis
from tests.integration.conftest import Api, Stack, running_api


@pytest.fixture
async def redis(stack: Stack) -> AsyncIterator[Redis]:
    client = create_redis(stack.settings)
    yield client
    await client.aclose()


class Budget:
    """A bucket of `limit` requests per minute, full when this object is created.

    The bucket's clock starts between `_started` and the first answer, and the refusal is decided
    between `_last_sent` and check(). Those bound the refill from both sides, so a limit wrong by
    one unit is noticed however long the test takes.
    """

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._started = self._last_sent = time.monotonic()
        self._first_answer: float | None = None
        self.allowed = 0

    def sending(self) -> None:
        self._last_sent = time.monotonic()

    def allow(self, count: int = 1) -> None:
        if self._first_answer is None:
            self._first_answer = time.monotonic()
        self.allowed += count

    async def spend(self, send: Callable[[], Awaitable[Response]], *, expect: int) -> Response:
        """Send until one request is refused, at most twice the limit; return the refusal."""
        for _ in range(2 * self._limit):
            self.sending()
            response = await send()
            if response.status_code == 429:
                self.check()
                return response
            assert response.status_code == expect, response.text
            self.allow()
        pytest.fail(f"no refusal after {self.allowed} requests; the limit is {self._limit}")

    def check(self) -> None:
        """Call right after a refusal: the limit and its refill were allowed, no more, no less."""
        longest = time.monotonic() - self._started
        shortest = max(0.0, self._last_sent - (self._first_answer or self._last_sent))
        assert self._limit + self._refill(shortest) <= self.allowed
        assert self.allowed <= self._limit + self._refill(longest)

    def _refill(self, seconds: float) -> int:
        return int(seconds * self._limit / 60)


async def _allowed(limiter: RateLimiter, policy: RateLimitPolicy, who: str, calls: int) -> int:
    async def one() -> bool:
        try:
            await limiter.check_identity(policy, who)
        except RateLimited:
            return False
        return True

    return sum(await asyncio.gather(*(one() for _ in range(calls))))


async def test_the_burst_is_the_limit_under_concurrency(redis: Redis) -> None:
    who, budget = secrets.token_hex(32), Budget(30)
    budget.allow(await _allowed(RateLimiter(redis), RateLimitPolicy.WRITE, who, 60))
    budget.check()


async def test_a_refusal_says_when_to_retry_and_costs_nothing(redis: Redis) -> None:
    limiter, who, budget = RateLimiter(redis), secrets.token_hex(32), Budget(30)
    refusal: RateLimited | None = None
    while refusal is None and budget.allowed < 60:
        before = await redis.get(f"rl:id:{who}:write")
        budget.sending()
        try:
            await limiter.check_identity(RateLimitPolicy.WRITE, who)
            budget.allow()
        except RateLimited as exc:
            refusal = exc
    assert refusal is not None
    budget.check()
    assert 1 <= (refusal.retry_after or 0) <= 2  # one unit refills every 2 s
    assert await redis.get(f"rl:id:{who}:write") == before


async def test_buckets_are_independent_and_expire(redis: Redis) -> None:
    limiter, who = RateLimiter(redis), secrets.token_hex(8)
    await _allowed(limiter, RateLimitPolicy.WRITE, who, 40)
    # Several requests each: a key lives only until its bucket is full again, 0.5 s after one read.
    assert await _allowed(limiter, RateLimitPolicy.READ, who, 60) == 60
    for _ in range(30):
        await limiter.check_ip(RateLimitPolicy.WRITE, who)
    for key in (f"rl:id:{who}:write", f"rl:id:{who}:read", f"rl:ip:{who}:write"):
        assert 0 < await redis.pttl(key) <= 60_000, key


async def test_routes_of_one_row_share_the_budget(api: Api) -> None:
    headers = api.auth(f"{secrets.token_hex(6)}@example.com", "organizer")
    missing = "/api/v1/events/019a4b7e-6c1d-7f3a-9b2e-5d8c4a1f0e77"
    ticket_type = f"{missing}/ticket-types/{missing[-36:]}"
    budget = Budget(30)
    for _ in range(15):
        assert (await api.client.patch(missing, json={}, headers=headers)).status_code == 404
        response = await api.client.delete(ticket_type, headers=headers)
        assert response.status_code == 404
    budget.allow(30)
    refused = await budget.spend(
        lambda: api.client.post("/api/v1/events", json={}, headers=headers), expect=422
    )
    assert refused.json()["code"] == "rate_limited"
    assert int(refused.headers["Retry-After"]) == refused.json()["retry_after_s"]
    [event, *_] = api.audit.of(AuditAction.RATE_LIMIT_EXCEEDED)
    assert event.fields["bucket"] == "identity"
    # Reading has its own budget.
    assert (await api.client.get("/api/v1/me", headers=headers)).status_code == 200


async def test_the_ip_bucket_runs_before_authentication(api: Api, redis: Redis) -> None:
    body = {"email": "a@example.com"}
    await Budget(30).spend(lambda: api.client.post("/api/v1/auth/dev-token", json=body), expect=200)
    [event, *_] = api.audit.of(AuditAction.RATE_LIMIT_EXCEEDED)
    assert event.fields["bucket"] == "ip"
    # Only keyed hashes in the keys, never the raw address (fd00::...).
    keys = [key.decode() async for key in redis.scan_iter("rl:ip:*")]
    assert keys and all(len(key.split(":")) == 4 for key in keys)


async def test_requests_without_a_token_spend_the_ip_budget(api: Api) -> None:
    await Budget(240).spend(lambda: api.client.get("/api/v1/me"), expect=401)


async def test_ipv6_addresses_share_the_bucket_of_their_64(migrated_stack: Stack) -> None:
    prefix = f"fd00:{secrets.randbits(16):x}:{secrets.randbits(16):x}"

    async def statuses(address: str, calls: int) -> list[int]:
        async with running_api(migrated_stack.settings, (address, 50000)) as api:
            return [
                (await api.client.post("/api/v1/auth/dev-token", json={})).status_code
                for _ in range(calls)
            ]

    budget = Budget(30)
    assert await statuses(f"{prefix}:1::1", 30) == [422] * 30
    budget.allow(30)
    # Same /64, another address: only what refilled meanwhile is left, never a new budget.
    async with running_api(migrated_stack.settings, (f"{prefix}:1:a:b:c:d", 50000)) as api:
        await budget.spend(lambda: api.client.post("/api/v1/auth/dev-token", json={}), expect=422)
    # Another /64: its own budget.
    assert await statuses(f"{prefix}:2::1", 30) == [422] * 30
