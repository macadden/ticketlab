"""GCRA buckets in real Redis (S-05; docs/spec/06-api.md, "Rate limits")."""

import asyncio
import secrets
from collections.abc import AsyncIterator

import pytest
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


async def _allowed(limiter: RateLimiter, policy: RateLimitPolicy, who: str, calls: int) -> int:
    async def one() -> bool:
        try:
            await limiter.check_identity(policy, who)
        except RateLimited:
            return False
        return True

    return sum(await asyncio.gather(*(one() for _ in range(calls))))


async def test_the_burst_is_the_limit_under_concurrency(redis: Redis) -> None:
    who = secrets.token_hex(32)
    allowed = await _allowed(RateLimiter(redis), RateLimitPolicy.WRITE, who, 45)
    assert 30 <= allowed <= 31  # one unit refills every 2 s


async def test_a_refusal_says_when_to_retry_and_costs_nothing(redis: Redis) -> None:
    limiter, who = RateLimiter(redis), secrets.token_hex(32)
    await _allowed(limiter, RateLimitPolicy.WRITE, who, 40)
    before = await redis.get(f"rl:id:{who}:write")
    with pytest.raises(RateLimited) as caught:
        await limiter.check_identity(RateLimitPolicy.WRITE, who)
    assert 1 <= (caught.value.retry_after or 0) <= 2
    assert await redis.get(f"rl:id:{who}:write") == before


async def test_buckets_are_independent_and_expire(redis: Redis) -> None:
    limiter, who = RateLimiter(redis), secrets.token_hex(8)
    await _allowed(limiter, RateLimitPolicy.WRITE, who, 40)
    await limiter.check_identity(RateLimitPolicy.READ, who)
    await limiter.check_ip(RateLimitPolicy.WRITE, who)
    for key in (f"rl:id:{who}:write", f"rl:id:{who}:read", f"rl:ip:{who}:write"):
        assert 0 < await redis.pttl(key) <= 60_000, key


async def test_routes_of_one_row_share_the_budget(api: Api) -> None:
    headers = api.auth(f"{secrets.token_hex(6)}@example.com", "organizer")
    missing = "/api/v1/events/019a4b7e-6c1d-7f3a-9b2e-5d8c4a1f0e77"
    ticket_type = f"{missing}/ticket-types/{missing[-36:]}"
    for _ in range(15):
        assert (await api.client.patch(missing, json={}, headers=headers)).status_code == 404
        response = await api.client.delete(ticket_type, headers=headers)
        assert response.status_code == 404
    responses = [
        await api.client.post("/api/v1/events", json={}, headers=headers) for _ in range(4)
    ]
    refused = responses[-1]
    assert refused.status_code == 429
    assert refused.json()["code"] == "rate_limited"
    assert int(refused.headers["Retry-After"]) == refused.json()["retry_after_s"]
    [event, *_] = api.audit.of(AuditAction.RATE_LIMIT_EXCEEDED)
    assert event.fields["bucket"] == "identity"
    # Reading has its own budget.
    assert (await api.client.get("/api/v1/me", headers=headers)).status_code == 200


async def test_the_ip_bucket_runs_before_authentication(api: Api, redis: Redis) -> None:
    body = {"email": "a@example.com"}
    statuses = [
        (await api.client.post("/api/v1/auth/dev-token", json=body)).status_code for _ in range(34)
    ]
    assert statuses[0] == 200 and statuses[-1] == 429
    [event, *_] = api.audit.of(AuditAction.RATE_LIMIT_EXCEEDED)
    assert event.fields["bucket"] == "ip"
    # Only keyed hashes in the keys, never the raw address (fd00::...).
    keys = [key.decode() async for key in redis.scan_iter("rl:ip:*")]
    assert keys and all(len(key.split(":")) == 4 for key in keys)


async def test_requests_without_a_token_spend_the_ip_budget(api: Api) -> None:
    statuses = [(await api.client.get("/api/v1/me")).status_code for _ in range(250)]
    assert statuses[0] == 401
    assert statuses[-1] == 429


async def test_ipv6_addresses_share_the_bucket_of_their_64(migrated_stack: Stack) -> None:
    prefix = f"fd00:{secrets.randbits(16):x}:{secrets.randbits(16):x}"

    async def last_status(address: str, calls: int) -> int:
        async with running_api(migrated_stack.settings, (address, 50000)) as api:
            for _ in range(calls):
                response = await api.client.post("/api/v1/auth/dev-token", json={})
        return response.status_code

    assert await last_status(f"{prefix}:1::1", 34) == 429
    assert await last_status(f"{prefix}:1:a:b:c:d", 1) == 429  # same /64, another address
    assert await last_status(f"{prefix}:2::1", 1) == 422  # another /64: its own budget
