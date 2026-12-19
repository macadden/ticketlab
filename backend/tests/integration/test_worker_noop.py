"""ADR 0011 proven with a real prefork worker in the production image (Linux, fork start method).

The worker runs from backend/Dockerfile on the stack network, like compose's worker-default. Each
prefork child builds its own asyncio.Runner, async engine and Redis client in worker_process_init
and runs noop's dependency check through them (05-async.md). The test client sends from the host.
"""

import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
from celery import Celery
from celery.exceptions import TimeoutError as CeleryTimeoutError
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import LogMessageWaitStrategy

from app.infrastructure.broker import broker_url, result_backend_url
from tests.integration.conftest import Stack

BACKEND_DIR = Path(__file__).resolve().parents[2]
IMAGE_TAG = "ticketlab-backend:integration"
RESULT_TIMEOUT_S = 60
BUILD_TIMEOUT_S = 900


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


@pytest.fixture
def worker(stack: Stack, backend_image: str) -> Iterator[DockerContainer]:
    container = DockerContainer(backend_image).with_network(stack.network)
    for name, value in stack.container_env().items():
        container = container.with_env(name, value)
    container = container.with_command(
        "celery -A app.worker.celery_app worker --pool prefork --concurrency 2 -Q default"
        " --loglevel INFO"
    ).waiting_for(LogMessageWaitStrategy(" ready."))
    with container:
        yield container


def _client(stack: Stack) -> Celery:
    client = Celery(
        "ticketlab-test-client",
        broker=broker_url(stack.settings),
        backend=result_backend_url(stack.settings),
    )
    client.conf.update(task_serializer="json", accept_content=["json"], result_serializer="json")
    return client


def _logs(container: DockerContainer) -> str:
    stdout, stderr = container.get_logs()
    return (stdout + stderr).decode(errors="replace")[-6000:]


def test_noop_runs_twice_in_real_prefork_children(stack: Stack, worker: DockerContainer) -> None:
    client = _client(stack)
    try:
        # The worker config keeps task_ignore_result=True; these messages ask for their result so
        # the test can observe the outcome (a remote failure re-raises here).
        results = [client.send_task("noop", queue="default", ignore_result=False) for _ in range(2)]
        try:
            outcomes = [result.get(timeout=RESULT_TIMEOUT_S) for result in results]
        except CeleryTimeoutError:
            pytest.fail(f"noop did not finish; worker logs:\n{_logs(worker)}")
        assert outcomes == [None, None], _logs(worker)
    finally:
        client.close()
    logs = _logs(worker)
    # Production start method: billiard forks on Linux (spawn would show SpawnPoolWorker).
    assert "ForkPoolWorker" in logs, logs
    assert logs.count("succeeded") >= 2, logs
