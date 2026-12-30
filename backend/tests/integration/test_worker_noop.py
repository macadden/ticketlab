"""ADR 0011 proven with a real prefork worker in the production image (Linux, fork start method).

The worker runs from backend/Dockerfile on the stack network, like compose's worker-default. Each
prefork child builds its own asyncio.Runner, async engine and Redis client in worker_process_init
and runs noop's dependency check through them (05-async.md). The test client sends from the host.
"""

from collections.abc import Iterator

import pytest
from celery import Celery
from celery.exceptions import TimeoutError as CeleryTimeoutError
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import LogMessageWaitStrategy

from app.infrastructure.broker import broker_url, result_backend_url
from app.infrastructure.celery_config import task_queues
from tests.integration.conftest import Stack
from tests.ryuk import start_ryuk

RESULT_TIMEOUT_S = 60


@pytest.fixture
def worker(stack: Stack, backend_image: str) -> Iterator[DockerContainer]:
    container = DockerContainer(backend_image).with_network(stack.network)
    for name, value in stack.container_env().items():
        container = container.with_env(name, value)
    container = container.with_command(
        "celery -A app.worker.celery_app worker --pool prefork --concurrency 2 -Q default"
        " --loglevel INFO"
    ).waiting_for(LogMessageWaitStrategy(" ready."))
    start_ryuk()
    with container:
        yield container


def _client(stack: Stack) -> Celery:
    client = Celery(
        "ticketlab-test-client",
        broker=broker_url(stack.settings),
        backend=result_backend_url(stack.settings),
    )
    # The queues exactly as the worker declares them: RabbitMQ refuses any other arguments.
    client.conf.update(
        task_serializer="json",
        accept_content=["json"],
        result_serializer="json",
        task_queues=task_queues(),
    )
    return client


def _logs(container: DockerContainer) -> str:
    stdout, stderr = container.get_logs()
    return (stdout + stderr).decode(errors="replace")[-6000:]


# Command lines of every process in the container, one per line (no ps in the slim image).
_LIST_PROCESSES = (
    "import glob\n"
    "for path in glob.glob('/proc/[0-9]*/cmdline'):\n"
    "    try:\n"
    "        print(open(path, 'rb').read().replace(b'\\0', b' ').decode(errors='replace'))\n"
    "    except OSError:\n"
    "        pass\n"
)


def _command_lines(container: DockerContainer) -> list[str]:
    exit_code, output = container.exec(["python", "-c", _LIST_PROCESSES])
    assert exit_code == 0, output
    return [line for line in output.decode().splitlines() if line.strip()]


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
    # Both results came back above. Celery's own "succeeded" INFO line is silenced on purpose
    # (celery.app.trace at WARNING, 14-logging.md: it prints the return value as free text), so the
    # log only shows both messages reaching this worker.
    assert logs.count("received") >= 2, logs
    assert "succeeded in" not in logs, logs
    # Production start method: billiard forks on Linux. A forked child keeps the parent's command
    # line; a spawned one runs "python -c 'from billiard.spawn import spawn_main ...'". (Before
    # Day 1C this read "ForkPoolWorker" from Celery's own log format, which the TicketLab log chain
    # replaces.)
    workers = [line for line in _command_lines(worker) if "celery" in line and "worker" in line]
    assert len(workers) >= 3, workers  # the main process and its two prefork children
    assert not any("spawn_main" in line for line in _command_lines(worker))
