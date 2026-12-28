"""Redis client factory (cache, stock filter, rate limits; never a source of truth or broker)."""

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

from app.infrastructure.settings import Settings

SOCKET_TIMEOUT_S = 2.0


def create_redis(settings: Settings) -> Redis:
    """No automatic retries, for any command (05-async.md, "Redis client").

    After a lost reply the client cannot know whether the command ran, and neither the rate limit
    nor the stock scripts are idempotent: a retry would count twice. It also makes a refused
    connection fail at once instead of after 3 to 5 s of backoff (S-05, S-27).
    """
    # db 0 for application keys; Celery's result backend uses db 1 (05-async.md).
    return Redis(
        host=settings.redis_host,
        port=settings.redis_port,
        password=settings.redis_password.get_secret_value(),
        db=0,
        socket_timeout=SOCKET_TIMEOUT_S,
        socket_connect_timeout=SOCKET_TIMEOUT_S,
        retry=Retry(NoBackoff(), 0),
    )
