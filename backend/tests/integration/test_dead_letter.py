"""A task out of retries reaches dead_letter (docs/spec/05-async.md, 15-errors.md; S-16).

A real prefork worker in the production image, with a test-only task module mounted into it.
"""

from collections.abc import Iterator
from typing import Any

import pytest
from kombu import Connection
from testcontainers.core.container import DockerContainer

from app.domain.ids import new_id
from app.infrastructure.broker import broker_url
from app.infrastructure.celery_config import create_producer_app
from tests.containers import wait_until
from tests.integration.conftest import Stack
from tests.integration.workers import log_lines, output, running_worker

TASK = "probe_always_failing"


@pytest.fixture
def worker(stack: Stack, backend_image: str) -> Iterator[DockerContainer]:
    env = stack.container_env()
    with running_worker(backend_image, env, network=stack.network, probe_tasks=True) as container:
        yield container


def _dead_letters(stack: Stack) -> list[Any]:
    found = []
    with Connection(broker_url(stack.settings), connect_timeout=2) as connection:
        channel = connection.channel()
        while (message := channel.basic_get("dead_letter", no_ack=True)) is not None:
            found.append(message)
    return found


def test_a_task_out_of_retries_is_dead_lettered_and_logged_once(
    stack: Stack, worker: DockerContainer
) -> None:
    # The worker declared dead_letter itself when it connected; empty it for this test.
    _dead_letters(stack)
    correlation_id = str(new_id())
    producer = create_producer_app(stack.settings)
    sent = producer.send_task(
        TASK, ignore_result=True, headers={"ticketlab_correlation_id": correlation_id}
    )
    producer.close()

    def failed() -> bool:
        return any(line["event"] == "task.failed" for line in log_lines(worker))

    wait_until(failed, "task.failed", timeout_s=30)
    letters: list[Any] = []
    wait_until(lambda: bool(letters.extend(_dead_letters(stack)) or letters), "dead letter")

    lines = log_lines(worker)
    [retry] = [line for line in lines if line["event"] == "task.retry_scheduled"]
    # Exactly one line at ERROR or above in the whole log: Celery's own copy is dropped.
    [failure] = [line for line in lines if line["level"] in {"error", "critical"}]
    assert failure["event"] == "task.failed"
    plain = [line for line in output(worker).splitlines() if not line.startswith("{")]
    assert not [line for line in plain if "Traceback" in line]
    assert (retry["level"], retry["outcome"], retry["countdown_s"]) == ("warning", "failure", 1)
    assert (retry["attempt"], failure["attempt"]) == (1, 2)
    assert failure["outcome"] == "error"
    assert "probe_always_failing" in failure["exc_info"]  # the stack trace
    for line in (retry, failure):
        assert line["correlation_id"] == correlation_id
        assert (line["task_id"], line["task_name"], line["queue"]) == (sent.id, TASK, "default")
        assert (line["max_retries"], line["exc_type"]) == (1, "DependencyUnavailable")

    [letter] = letters
    assert letter.headers["id"] == sent.id
    assert letter.headers["ticketlab_correlation_id"] == correlation_id
    assert letter.headers["x-death"][0]["queue"] == "default"


def test_the_compose_healthcheck_answers(worker: DockerContainer) -> None:
    # The worker publishes with confirms, its remote-control replies included.
    exit_code, output = worker.exec(
        ["sh", "-c", "celery -A app.worker.celery_app inspect ping --timeout 5"]
    )
    assert exit_code == 0, output
    assert b"pong" in output
