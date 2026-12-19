"""Redis client factory (cache, stock filter, rate limits; never a source of truth or broker)."""

from redis.asyncio import Redis

from app.infrastructure.settings import Settings

SOCKET_TIMEOUT_S = 2.0


def create_redis(settings: Settings) -> Redis:
    # db 0 for application keys; Celery's result backend uses db 1 (05-async.md).
    return Redis(
        host=settings.redis_host,
        port=settings.redis_port,
        password=settings.redis_password.get_secret_value(),
        db=0,
        socket_timeout=SOCKET_TIMEOUT_S,
        socket_connect_timeout=SOCKET_TIMEOUT_S,
    )
