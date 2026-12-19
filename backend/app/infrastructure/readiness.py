"""Dependency checks behind GET /api/v1/health/ready and the noop verification task.

Each check catches only its driver's failure types and re-raises DependencyUnavailable with the
dependency name in log_context; the driver message never reaches the client (S-27, CWE-209).
Fail closed: any failure or timeout means "not ready".
"""

import asyncio

import amqp.exceptions
import kombu.exceptions
import redis.exceptions
import sqlalchemy.exc
from kombu import Connection
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.infrastructure.errors import DependencyUnavailable

CHECK_TIMEOUT_S = 2.0


async def check_postgres(engine: AsyncEngine) -> None:
    try:
        async with asyncio.timeout(CHECK_TIMEOUT_S), engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
    except (sqlalchemy.exc.SQLAlchemyError, OSError, TimeoutError) as exc:
        raise DependencyUnavailable(log_context={"dependency": "postgres"}) from exc


async def check_redis(client: Redis) -> None:
    try:
        async with asyncio.timeout(CHECK_TIMEOUT_S):
            await client.ping()
    except (redis.exceptions.RedisError, OSError, TimeoutError) as exc:
        raise DependencyUnavailable(log_context={"dependency": "redis"}) from exc


def _connect_broker(url: str) -> None:
    with Connection(url, connect_timeout=CHECK_TIMEOUT_S) as connection:
        connection.connect()


async def check_rabbitmq(url: str) -> None:
    # kombu is blocking: run it in a worker thread, never on the event loop.
    try:
        async with asyncio.timeout(CHECK_TIMEOUT_S * 2):
            await asyncio.to_thread(_connect_broker, url)
    except (
        kombu.exceptions.KombuError,
        amqp.exceptions.AMQPError,
        OSError,
        TimeoutError,
    ) as exc:
        raise DependencyUnavailable(log_context={"dependency": "rabbitmq"}) from exc


async def check_dependencies(engine: AsyncEngine, client: Redis, rabbitmq_url: str) -> None:
    await check_postgres(engine)
    await check_redis(client)
    await check_rabbitmq(rabbitmq_url)
