"""A task that kills its process is retried a bounded number of times (ADR 0020; S-16).

A real prefork worker in the production image. Runs are counted in a file, not in the log.
"""

from collections.abc import Iterator

import pytest
from testcontainers.core.container import DockerContainer

from app.domain.ids import new_id
from app.infrastructure.celery_config import create_producer_app
from tests.containers import RabbitServer, rabbitmq_server, wait_until
from tests.integration.workers import log_lines, output, running_worker, throwaway_env


@pytest.fixture(scope="module")
def rabbit() -> Iterator[RabbitServer]:
    with rabbitmq_server() as server:
        yield server


@pytest.fixture
def worker(rabbit: RabbitServer, backend_image: str) -> Iterator[DockerContainer]:
    with running_worker(backend_image, throwaway_env(rabbit), probe_tasks=True) as container:
        yield container


def _runs(worker: DockerContainer, task: str) -> int:
    exit_code, written = worker.exec(["cat", f"/tmp/{task}"])
    return len(written) if exit_code == 0 else 0


def _send(rabbit: RabbitServer, task: str, queue: str, headers: dict[str, str]) -> str:
    producer = create_producer_app(rabbit.settings)
    sent = producer.send_task(task, queue=queue, ignore_result=True, headers=headers)
    producer.close()
    return str(sent.id)


def _messages(rabbit: RabbitServer, queue: str) -> int:
    """Ready and unacknowledged."""
    listed = rabbit.ctl("list_queues", "--vhost", "ticketlab", "name", "messages")
    return int(dict(line.split() for line in listed.splitlines()[1:])[queue])


def _wait_for_the_end(worker: DockerContainer, task: str, runs: int) -> None:
    """Until task.failed, or one run too many: without a limit the runs never end."""

    def ended() -> bool:
        return bool(log_lines(worker, event="task.failed")) or _runs(worker, task) > runs

    wait_until(ended, "the end of the retries", timeout_s=60)
    assert _runs(worker, task) == runs


def _assert_only_json_and_one_error(worker: DockerContainer, kills: int) -> None:
    lines = log_lines(worker)
    assert [line["event"] for line in lines if line["level"] in {"error", "critical"}] == [
        "task.failed"
    ]
    exits = [line for line in lines if "exited with" in line["event"]]
    assert [line["level"] for line in exits] == ["warning"] * kills
    assert all("SIGKILL" in line["event"] for line in exits)
    # The start banner is the only plain text: nothing goes round the format and the redaction.
    plain = [line for line in output(worker).splitlines() if not line.startswith("{")]
    assert not [line for line in plain if "exited" in line or "Error" in line or "Trace" in line]


def test_a_task_that_kills_its_process_ends_in_dead_letter(
    rabbit: RabbitServer, worker: DockerContainer
) -> None:
    correlation_id = str(new_id())
    task_id = _send(rabbit, "probe_dies", "default", {"ticketlab_correlation_id": correlation_id})
    _wait_for_the_end(worker, "probe_dies", runs=4)
    wait_until(lambda: _messages(rabbit, "dead_letter") == 1, "dead letter", timeout_s=10)
    assert _messages(rabbit, "default") == 0

    retries = log_lines(worker, event="task.retry_scheduled")
    [failure] = log_lines(worker, event="task.failed")
    assert [line["attempt"] for line in (*retries, failure)] == [1, 2, 3, 4]
    assert [line["countdown_s"] for line in retries] == [4, 4, 4]
    for line in (*retries, failure):
        assert line["correlation_id"] == correlation_id
        assert (line["task_name"], line["task_id"]) == ("probe_dies", task_id)
        assert (line["queue"], line["max_retries"]) == ("default", 3)
        assert line["exc_type"] == "WorkerLostError"
    _assert_only_json_and_one_error(worker, kills=4)


def test_a_periodic_task_that_kills_its_process_runs_once(
    rabbit: RabbitServer, worker: DockerContainer
) -> None:
    dead_before = _messages(rabbit, "dead_letter")
    task_id = _send(rabbit, "probe_periodic_dies", "periodic", {})
    _wait_for_the_end(worker, "probe_periodic_dies", runs=1)
    wait_until(lambda: _messages(rabbit, "periodic") == 0, "the message", timeout_s=10)
    assert _messages(rabbit, "dead_letter") == dead_before
    assert log_lines(worker, event="task.retry_scheduled") == []
    [failure] = log_lines(worker, event="task.failed")
    assert (failure["task_id"], failure["queue"]) == (task_id, "periodic")
    assert (failure["attempt"], failure["max_retries"]) == (1, 0)
    # Beat sends no id, and the one its run made died with the process.
    assert "correlation_id" not in failure
    _assert_only_json_and_one_error(worker, kills=1)
