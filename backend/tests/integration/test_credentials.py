"""S-12: no default broker or cache credentials."""

import json

import pytest
import redis.exceptions
from amqp.exceptions import AccessRefused
from kombu import Connection
from redis.asyncio import Redis

from app.infrastructure.redis_client import create_redis
from tests.integration.conftest import Stack


def _connect(url: str) -> None:
    with Connection(url, connect_timeout=5) as connection:
        connection.connect()


def test_s12_rabbitmq_has_only_the_ticketlab_user(stack: Stack) -> None:
    # Asked of the broker itself: a refused guest login from outside would also happen because
    # RabbitMQ limits guest to loopback, so it would not prove guest is absent.
    code, output = stack.rabbitmq.exec(["rabbitmqctl", "list_users", "--formatter", "json", "-q"])
    assert code == 0, output
    users = {user["user"] for user in json.loads(output)}
    assert users == {"ticketlab"}


def test_s12_rabbitmq_has_only_the_ticketlab_vhost(stack: Stack) -> None:
    code, output = stack.rabbitmq.exec(["rabbitmqctl", "list_vhosts", "--formatter", "json", "-q"])
    assert code == 0, output
    assert {vhost["name"] for vhost in json.loads(output)} == {"ticketlab"}


def test_s12_rabbitmq_rejects_a_wrong_password(stack: Stack) -> None:
    settings = stack.settings
    url = f"amqp://ticketlab:wrong@{settings.rabbitmq_host}:{settings.rabbitmq_port}/ticketlab"
    with pytest.raises(AccessRefused):
        _connect(url)


async def test_s12_redis_requires_the_password(stack: Stack) -> None:
    settings = stack.settings
    anonymous = Redis(host=settings.redis_host, port=settings.redis_port)
    try:
        with pytest.raises(redis.exceptions.AuthenticationError):
            await anonymous.ping()
    finally:
        await anonymous.aclose()
    client = create_redis(settings)
    try:
        assert await client.ping() is True
    finally:
        await client.aclose()
