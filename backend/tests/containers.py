"""Throwaway Redis and RabbitMQ containers for tests that restart or break them.

Never the session `stack` of tests/integration/conftest.py, which every other test shares. The host
port is fixed for the life of the container: a restart would move an ephemeral one, and a client
that reconnects to the same address is exactly what these tests check.
"""

import asyncio
import secrets
import socket
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass

import pytest
from kombu import Connection
from redis import Redis
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import LogMessageWaitStrategy

from app.infrastructure.broker import broker_url
from app.infrastructure.settings import Settings
from tests.factories import make_settings
from tests.integration.conftest import compose_images, docker_unavailable_reason

READY_TIMEOUT_S = 90


def wait_until(check: Callable[[], object], what: str, timeout_s: float = READY_TIMEOUT_S) -> None:
    """Poll until `check` returns a truthy value or None; exceptions mean "not yet"."""
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            if check() in (None, True):
                return
        except Exception as exc:
            if time.monotonic() > deadline:
                raise TimeoutError(f"{what}: not ready") from exc
        if time.monotonic() > deadline:
            raise TimeoutError(f"{what}: not ready")
        time.sleep(0.3)


def _free_port() -> int:
    """A port below the ephemeral ranges of macOS (49152) and Linux (32768).

    One the system picked could be taken by an outgoing connection before Docker binds it.
    """
    for _ in range(50):
        port = 20_000 + secrets.randbelow(10_000)
        with socket.socket() as probe:
            try:
                probe.bind(("", port))  # every interface, as Docker publishes it
            except OSError:
                continue
        return port
    raise RuntimeError("no free port between 20000 and 29999")


def _images() -> dict[str, str]:
    reason = docker_unavailable_reason()
    if reason is not None:
        pytest.skip(reason)
    return compose_images()


@dataclass(frozen=True)
class RedisServer:
    settings: Settings
    container: DockerContainer

    def wait_ready(self) -> None:
        """Checked with a separate client, so the client under test meets the server first."""

        def ping() -> None:
            with Redis(
                host=self.settings.redis_host,
                port=self.settings.redis_port,
                password=self.settings.redis_password.get_secret_value(),
                socket_timeout=1,
            ) as client:
                client.ping()

        wait_until(ping, "Redis")

    async def restart(self) -> None:
        """Every key is lost: Redis has no persistence, here and in Compose."""
        await asyncio.to_thread(self.container.get_wrapped_container().restart)
        await asyncio.to_thread(self.wait_ready)


@contextmanager
def redis_server() -> Iterator[RedisServer]:
    image, port, password = _images()["redis"], _free_port(), secrets.token_hex(16)
    container = (
        DockerContainer(image)
        .with_command(f"redis-server --requirepass {password} --save ''")
        .with_bind_ports(6379, port)
        .waiting_for(LogMessageWaitStrategy("Ready to accept connections"))
    )
    with container:
        settings = make_settings(
            "local", redis_host="127.0.0.1", redis_port=port, redis_password=password
        )
        server = RedisServer(settings, container)
        server.wait_ready()
        yield server


@dataclass(frozen=True)
class RabbitServer:
    settings: Settings
    container: DockerContainer

    def connection(self) -> Connection:
        return Connection(broker_url(self.settings), connect_timeout=2)

    def ctl(self, *args: str) -> str:
        exit_code, output = self.container.exec(["rabbitmqctl", "--quiet", *args])
        text = output.decode()
        assert exit_code == 0, text
        return text

    def wait_ready(self) -> None:
        def connect() -> None:
            with self.connection() as connection:
                connection.connect()

        wait_until(connect, "RabbitMQ")


@contextmanager
def rabbitmq_server() -> Iterator[RabbitServer]:
    image, port, password = _images()["rabbitmq"], _free_port(), secrets.token_hex(16)
    container = (
        DockerContainer(image)
        .with_kwargs(hostname="rabbitmq")
        .with_env("RABBITMQ_DEFAULT_USER", "ticketlab")
        .with_env("RABBITMQ_DEFAULT_PASS", password)
        .with_env("RABBITMQ_DEFAULT_VHOST", "ticketlab")
        .with_bind_ports(5672, port)
        .waiting_for(LogMessageWaitStrategy("Server startup complete"))
    )
    with container:
        settings = make_settings(
            "local", rabbitmq_host="127.0.0.1", rabbitmq_port=port, rabbitmq_password=password
        )
        server = RabbitServer(settings, container)
        server.wait_ready()
        yield server
