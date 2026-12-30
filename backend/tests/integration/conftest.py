"""Real PostgreSQL, Redis and RabbitMQ through testcontainers, built like infra/compose.local.yml.

The images are read from infra/compose.local.yml itself (13-runtime.md, "Dependabot update policy"),
so a Dependabot pull request that bumps a tag there runs these tests on the new image. The same
S-11 role bootstrap (scripts/bootstrap_db_roles.sql through the initdb hook) and the same S-12
credentials, on one Docker network whose aliases match the compose service names.
Host-side tests use the mapped ports; containers (the worker built from backend/Dockerfile) use the
aliases. Without Docker every test here is skipped with an explicit reason.
"""

import asyncio
import ipaddress
import json
import os
import secrets
import subprocess
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

# testcontainers' reaper (Ryuk) bind-mounts the daemon socket. On Docker Desktop for Mac the client
# socket (~/.docker/run/docker.sock) cannot be mounted; inside the Docker VM, as on Linux CI, the
# daemon socket is /var/run/docker.sock. Set before testcontainers is imported; overridable.
os.environ.setdefault("TESTCONTAINERS_DOCKER_SOCKET_OVERRIDE", "/var/run/docker.sock")

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from kombu import Connection
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from testcontainers.core.container import DockerContainer
from testcontainers.core.network import Network
from testcontainers.core.wait_strategies import LogMessageWaitStrategy

from app.adapters.local.dev_tokens import DevTokenIssuer
from app.infrastructure.broker import broker_url
from app.infrastructure.container import Infrastructure, build_infrastructure
from app.infrastructure.db.engine import database_url
from app.infrastructure.settings import Settings
from app.main import create_app
from tests.conftest import running_client
from tests.factories import TEST_JWT_DEV_SECRET, make_settings
from tests.fakes.audit import InMemoryAuditTrail
from tests.fakes.failures import InMemoryFailureLog
from tests.integration.alembic_cli import run_alembic
from tests.ryuk import start_ryuk

REPO_DIR = Path(__file__).resolve().parents[3]
COMPOSE_FILE = REPO_DIR / "infra" / "compose.local.yml"
COMPOSE_TIMEOUT_S = 60
BACKEND_DIR = REPO_DIR / "backend"
IMAGE_TAG = "ticketlab-backend:integration"
BUILD_TIMEOUT_S = 900
STARTUP_TIMEOUT_S = 120


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if "tests/integration/" in str(item.path).replace("\\", "/"):
            item.add_marker(pytest.mark.integration)


def compose_images() -> dict[str, str]:
    """Image of each service in infra/compose.local.yml, as `docker compose config` resolves it.

    `--no-interpolate` leaves the `${VAR:?}` passwords unresolved: the command needs no infra/.env
    (there is none in CI) and never reads local secrets into the test process. Image tags must
    therefore not use variables, which is checked here.
    """
    result = subprocess.run(
        [
            "docker",
            "compose",
            "--file",
            str(COMPOSE_FILE),
            "config",
            "--no-interpolate",
            "--format",
            "json",
        ],
        capture_output=True,
        text=True,
        timeout=COMPOSE_TIMEOUT_S,
    )
    assert result.returncode == 0, f"docker compose config failed:\n{result.stderr[-4000:]}"
    services = json.loads(result.stdout)["services"]
    images = {name: service["image"] for name, service in services.items() if "image" in service}
    with_variables = sorted(name for name, image in images.items() if "$" in image)
    assert not with_variables, f"image tags must not use variables: {with_variables}"
    return images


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
            "TICKETLAB_IDENTITY_PEPPER": self.settings.identity_pepper.get_secret_value(),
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
    images = compose_images()
    start_ryuk()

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
            DockerContainer(images["postgres"])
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
            DockerContainer(images["redis"])
            .with_network(network)
            .with_network_aliases("redis")
            .with_command(f"redis-server --requirepass {passwords['redis_password']} --save ''")
            .with_exposed_ports(6379)
            .waiting_for(LogMessageWaitStrategy("Ready to accept connections"))
        )
        rabbitmq = (
            DockerContainer(images["rabbitmq"])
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


@pytest.fixture(scope="session")
def backend_image(stack: Stack) -> str:
    # The docker CLI (BuildKit) is required: the Dockerfile uses RUN --mount=type=cache.
    result = subprocess.run(
        ["docker", "build", "--quiet", "--tag", IMAGE_TAG, str(BACKEND_DIR)],
        capture_output=True,
        text=True,
        timeout=BUILD_TIMEOUT_S,
    )
    assert result.returncode == 0, f"image build failed:\n{result.stderr[-4000:]}"
    inspect = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{.Config.User}}", IMAGE_TAG],
        capture_output=True,
        text=True,
        check=True,
    )
    # The image runs as the non-root user created in backend/Dockerfile (.claude/rules/infra.md).
    assert inspect.stdout.strip() == "ticketlab"
    return IMAGE_TAG


@dataclass(frozen=True)
class Api:
    """The real app over the migrated stack. `audit` and `failures` are in use unless the app was
    started with `real_logs`."""

    app: FastAPI
    client: AsyncClient
    audit: InMemoryAuditTrail
    settings: Settings
    issuer: DevTokenIssuer
    infrastructure: Infrastructure
    failures: InMemoryFailureLog

    def auth(self, email: str, *groups: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.issuer.issue(email, groups)}"}

    def from_another_ip(self) -> AsyncClient:
        """A client in its own /64: many buyers must not share one IP bucket (S-05)."""
        transport = ASGITransport(app=self.app, client=random_peer())
        return AsyncClient(transport=transport, base_url="http://localhost")


def random_peer() -> tuple[str, int]:
    """A socket peer in a /64 of its own for each test, so tests never share an IP bucket."""
    network = (0xFD00 << 48) | secrets.randbits(48)
    return str(ipaddress.IPv6Address((network << 64) | 1)), 50000


@asynccontextmanager
async def running_api(
    settings: Settings, peer: tuple[str, int], *, real_logs: bool = False
) -> AsyncIterator[Api]:
    infrastructure = build_infrastructure(settings)
    audit, failures = InMemoryAuditTrail(), InMemoryFailureLog()
    if not real_logs:
        infrastructure.audit_trail, infrastructure.failure_log = audit, failures
    app = create_app(settings, infrastructure=infrastructure)
    async with running_client(app, peer=peer) as client:
        issuer = DevTokenIssuer(TEST_JWT_DEV_SECRET)
        yield Api(app, client, audit, settings, issuer, infrastructure, failures)


@pytest.fixture
async def api(migrated_stack: Stack) -> AsyncIterator[Api]:
    async with running_api(migrated_stack.settings, random_peer()) as running:
        yield running


@pytest.fixture(scope="session")
def migrated_stack(stack: Stack) -> Stack:
    """The stack with every migration applied."""
    result = run_alembic(stack.settings, "upgrade", "head")
    assert result.returncode == 0, result.stderr[-2000:]
    return stack
