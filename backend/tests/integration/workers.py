"""A real prefork worker in the production image, with the probe tasks mounted when asked."""

import json
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from testcontainers.core.container import DockerContainer
from testcontainers.core.network import Network
from testcontainers.core.wait_strategies import LogMessageWaitStrategy

from tests.compose import worker_queues
from tests.containers import RabbitServer
from tests.ryuk import start_ryuk

PROBE_DIR = Path(__file__).parent / "worker_probe"


@contextmanager
def running_worker(
    image: str,
    env: Mapping[str, str],
    *,
    network: Network | None = None,
    service: str = "worker-default",
    probe_tasks: bool = False,
    flags: str = "",
) -> Iterator[DockerContainer]:
    container = (
        DockerContainer(image)
        # Reaches a throwaway container by its host port, on Docker Desktop and on Linux.
        .with_kwargs(extra_hosts={"host.docker.internal": "host-gateway"})
        .with_env("TICKETLAB_LOG_FORMAT", "json")
        .with_env("TICKETLAB_SERVICE_NAME", service)
    )
    if network is not None:
        container = container.with_network(network)
    for name, value in env.items():
        container = container.with_env(name, value)
    queues = ",".join(worker_queues()[service])
    include = ""
    if probe_tasks:
        container = container.with_volume_mapping(str(PROBE_DIR), "/probe", "ro").with_env(
            "PYTHONPATH", "/probe"
        )
        include = " --include probe_tasks"
    container = container.with_command(
        f"celery -A app.worker.celery_app worker{include} --pool prefork"
        f" --concurrency 1 -Q {queues} --loglevel INFO{flags}"
    ).waiting_for(LogMessageWaitStrategy(" ready."))
    start_ryuk()
    with container:
        yield container


def output(container: DockerContainer) -> str:
    stdout, stderr = container.get_logs()
    return (stdout + stderr).decode(errors="replace")


def log_lines(container: DockerContainer, **matching: Any) -> list[dict[str, Any]]:
    """The JSON log lines whose fields have these values."""
    lines = [json.loads(line) for line in output(container).splitlines() if line.startswith("{")]
    return [line for line in lines if matching.items() <= line.items()]


def broker_env(rabbit: RabbitServer) -> dict[str, str]:
    return {
        "TICKETLAB_RABBITMQ_HOST": "host.docker.internal",
        "TICKETLAB_RABBITMQ_PORT": str(rabbit.settings.rabbitmq_port),
        "TICKETLAB_RABBITMQ_PASSWORD": rabbit.settings.rabbitmq_password.get_secret_value(),
    }


def throwaway_env(rabbit: RabbitServer) -> dict[str, str]:
    """A worker on a throwaway broker, for probe tasks that need neither database nor Redis."""
    return {
        "TICKETLAB_RUNTIME": "local",
        **broker_env(rabbit),
        "TICKETLAB_IDENTITY_PEPPER": rabbit.settings.identity_pepper.get_secret_value(),
        "TICKETLAB_DB_HOST": "127.0.0.1",
        "TICKETLAB_DB_APP_PASSWORD": "x" * 20,
        "TICKETLAB_REDIS_HOST": "127.0.0.1",
        "TICKETLAB_REDIS_PASSWORD": "x" * 20,
    }
