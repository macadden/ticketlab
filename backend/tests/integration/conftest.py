"""Real PostgreSQL, Redis and RabbitMQ through testcontainers, built like infra/compose.local.yml.

Same images, the same S-11 role bootstrap (scripts/bootstrap_db_roles.sql through the initdb hook)
and the same S-12 credentials, on one Docker network whose aliases match the compose service names.
Host-side tests use the mapped ports; containers (the worker built from backend/Dockerfile) use the
aliases. Without Docker every test here is skipped with an explicit reason.
"""

import asyncio
import os
import secrets
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

# testcontainers' reaper (Ryuk) bind-mounts the daemon socket. On Docker Desktop for Mac the client
# socket (~/.docker/run/docker.sock) cannot be mounted; inside the Docker VM, as on Linux CI, the
# daemon socket is /var/run/docker.sock. Set before testcontainers is imported; overridable.
os.environ.setdefault("TESTCONTAINERS_DOCKER_SOCKET_OVERRIDE", "/var/run/docker.sock")

import pytest
from kombu import Connection
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from testcontainers.core.container import DockerContainer
from testcontainers.core.network import Network
from testcontainers.core.wait_strategies import LogMessageWaitStrategy

from app.infrastructure.broker import broker_url
from app.infrastructure.db.engine import database_url
from app.infrastructure.settings import Settings
from tests.factories import make_settings

REPO_DIR = Path(__file__).resolve().parents[3]
POSTGRES_IMAGE = "postgres:16.16-trixie"
REDIS_IMAGE = "redis:7.4.12-bookworm"
RABBITMQ_IMAGE = "rabbitmq:4.3.7-management"
STARTUP_TIMEOUT_S = 120


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if "tests/integration/" in str(item.path).replace("\\", "/"):
            item.add_marker(pytest.mark.integration)


def docker_unavailable_reason() -> str | None:
    try:
        import docker

        docker.from_env().ping()
    except Exception as exc:  # noqa: BLE001 - any failure means "no usable Docker daemon"
        return f"Docker is not available ({type(exc).__name__}); integration tests need it"
    return None


@dataclass(frozen=True)
class Stack:
    settings: Settings  # host-side view (mapped ports)
    network: Network
    passwords: dict[str, str]
    postgres: DockerContainer
    rabbitmq: DockerContainer

    def container_env(self) -> dict[str, str]:
        """TICKETLAB_* for a container on the stack network, as compose's x-backend-env."""
        return {
            "TICKETLAB_RUNTIME": "local",
            "TICKETLAB_DB_HOST": "postgres",
            "TICKETLAB_DB_APP_PASSWORD": self.passwords["db_app_password"],
            "TICKETLAB_REDIS_HOST": "redis",
            "TICKETLAB_REDIS_PASSWORD": self.passwords["redis_password"],
            "TICKETLAB_RABBITMQ_HOST": "rabbitmq",
            "TICKETLAB_RABBITMQ_PASSWORD": self.passwords["rabbitmq_password"],
        }


def _retry(check: Callable[[], None], what: str) -> None:
    deadline = time.monotonic() + STARTUP_TIMEOUT_S
    while True:
        try:
            check()
            return
        except Exception as exc:  # polling a service that is still starting; re-raised below
            if time.monotonic() > deadline:
                raise TimeoutError(f"{what} did not become ready") from exc
            time.sleep(1)


def _select_one(settings: Settings) -> None:
    async def probe() -> None:
        engine = create_async_engine(database_url(settings))
        try:
            async with engine.connect() as connection:
                await connection.execute(text("SELECT 1"))
        finally:
            await engine.dispose()

    asyncio.run(probe())


def _broker_connect(url: str) -> None:
    with Connection(url, connect_timeout=2) as connection:
        connection.connect()


@pytest.fixture(scope="session")
def stack() -> Iterator[Stack]:
    reason = docker_unavailable_reason()
    if reason is not None:
        pytest.skip(reason)

    passwords = {
        name: secrets.token_hex(16)
        for name in (
            "postgres",
            "db_app_password",
            "db_migrator_password",
            "redis_password",
            "rabbitmq_password",
        )
    }
    with Network() as network:
        postgres = (
            DockerContainer(POSTGRES_IMAGE)
            .with_network(network)
            .with_network_aliases("postgres")
            .with_env("POSTGRES_USER", "postgres")
            .with_env("POSTGRES_PASSWORD", passwords["postgres"])
            .with_env("POSTGRES_DB", "ticketlab")
            .with_env("TICKETLAB_DB_APP_PASSWORD", passwords["db_app_password"])
            .with_env("TICKETLAB_DB_MIGRATOR_PASSWORD", passwords["db_migrator_password"])
            .with_volume_mapping(
                str(REPO_DIR / "infra" / "postgres" / "initdb"), "/docker-entrypoint-initdb.d", "ro"
            )
            .with_volume_mapping(str(REPO_DIR / "scripts"), "/ticketlab-scripts", "ro")
            # Every statement is logged, so tests can prove no password ever reaches the server.
            .with_command("postgres -c log_statement=all")
            .with_exposed_ports(5432)
            .waiting_for(LogMessageWaitStrategy("init process complete"))
        )
        redis = (
            DockerContainer(REDIS_IMAGE)
            .with_network(network)
            .with_network_aliases("redis")
            .with_command(f"redis-server --requirepass {passwords['redis_password']} --save ''")
            .with_exposed_ports(6379)
            .waiting_for(LogMessageWaitStrategy("Ready to accept connections"))
        )
        rabbitmq = (
            DockerContainer(RABBITMQ_IMAGE)
            .with_network(network)
            .with_network_aliases("rabbitmq")
            .with_kwargs(hostname="rabbitmq")
            .with_env("RABBITMQ_DEFAULT_USER", "ticketlab")
            .with_env("RABBITMQ_DEFAULT_PASS", passwords["rabbitmq_password"])
            .with_env("RABBITMQ_DEFAULT_VHOST", "ticketlab")
            .with_exposed_ports(5672)
            .waiting_for(LogMessageWaitStrategy("Server startup complete"))
        )
        with postgres, redis, rabbitmq:
            settings = make_settings(
                "local",
                db_host=postgres.get_container_host_ip(),
                db_port=int(postgres.get_exposed_port(5432)),
                redis_host=redis.get_container_host_ip(),
                redis_port=int(redis.get_exposed_port(6379)),
                rabbitmq_host=rabbitmq.get_container_host_ip(),
                rabbitmq_port=int(rabbitmq.get_exposed_port(5672)),
                db_app_password=passwords["db_app_password"],
                db_migrator_password=passwords["db_migrator_password"],
                redis_password=passwords["redis_password"],
                rabbitmq_password=passwords["rabbitmq_password"],
            )
            _retry(lambda: _select_one(settings), "PostgreSQL as ticketlab_app")
            _retry(lambda: _broker_connect(broker_url(settings)), "RabbitMQ")
            yield Stack(
                settings=settings,
                network=network,
                passwords=passwords,
                postgres=postgres,
                rabbitmq=rabbitmq,
            )
