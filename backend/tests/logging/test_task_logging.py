"""Task context and outcome lines (docs/spec/14-logging.md, "Correlation" and "Workers"; S-26).

The real worker is exercised in tests/integration/test_dead_letter.py.
"""

import logging
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
import structlog
from celery import Celery
from celery.exceptions import Reject, Retry
from celery.signals import task_failure, task_postrun, task_prerun, task_retry
from celery.utils.serialization import UnpickleableExceptionWrapper

from app.domain.ids import new_id
from app.ports.errors import DependencyUnavailable
from app.services.recovery import ReconcileResult, StockCorrection, SweepResult
from app.worker import task_logging
from app.worker.tasks import reservations, stock
from tests.factories import set_required_env
from tests.logging.conftest import JsonLineReader

pytestmark = pytest.mark.logging


@pytest.fixture(autouse=True)
def _clean_context() -> Iterator[None]:
    structlog.contextvars.clear_contextvars()
    yield
    structlog.contextvars.clear_contextvars()


class _Task:
    """What the receivers read of a Celery task."""

    name = "expire_reservation"
    max_retries = 3

    def __init__(self, header: object = None) -> None:
        assert task_logging  # imported for its signal receivers
        self.request = SimpleNamespace(
            id="task-1",
            retries=1,
            delivery_info={"routing_key": "default"},
            ticketlab_correlation_id=header,
        )


def test_prerun_binds_the_message_context_and_postrun_clears_it() -> None:
    structlog.contextvars.bind_contextvars(actor_id="left over from another task")
    correlation_id = str(new_id())
    task = _Task(correlation_id)
    task_prerun.send(sender=task, task=task)
    assert structlog.contextvars.get_contextvars() == {
        "correlation_id": correlation_id,
        "task_name": "expire_reservation",
        "task_id": "task-1",
        "queue": "default",
        "attempt": 2,
        "max_retries": 3,
    }
    task_postrun.send(sender=task, task=task)
    assert structlog.contextvars.get_contextvars() == {}


@pytest.mark.parametrize("header", [None, "", "not-a-uuid\nforged line", 7])
def test_a_missing_or_foreign_correlation_id_is_replaced(header: object) -> None:
    task = _Task(header)
    task_prerun.send(sender=task, task=task)
    bound = structlog.contextvars.get_contextvars()["correlation_id"]
    assert uuid.UUID(bound).version == 7


@pytest.mark.parametrize(
    ("when", "expected"), [(8, 8), (8.2, 8), (timedelta(minutes=5), 300), (None, 0)]
)
def test_a_retry_is_a_warning_with_its_countdown(
    json_logging: Callable[..., None], json_lines: JsonLineReader, when: Any, expected: int
) -> None:
    json_logging()
    cause = DependencyUnavailable(log_context={"dependency": "redis"})
    if isinstance(when, timedelta):
        when = datetime.now(UTC) + when
    task_retry.send(sender=_Task(), request=None, reason=Retry(exc=cause, when=when), einfo=None)
    [line] = json_lines()
    assert (line["event"], line["level"], line["outcome"]) == (
        "task.retry_scheduled",
        "warning",
        "failure",
    )
    assert line["exc_type"] == "DependencyUnavailable"
    assert abs(line["countdown_s"] - expected) <= 1


def test_a_failure_outside_a_child_still_names_its_task(
    json_logging: Callable[..., None], json_lines: JsonLineReader
) -> None:
    # Celery sends task_failure from the main process too, where task_prerun bound nothing.
    json_logging()
    try:
        raise RuntimeError("boom for ana@example.com")
    except RuntimeError as exc:
        task_failure.send(sender=_Task(), task_id="task-1", exception=exc)
    [line] = json_lines()
    assert (line["event"], line["level"], line["outcome"]) == ("task.failed", "error", "error")
    assert (line["task_id"], line["queue"], line["attempt"]) == ("task-1", "default", 2)
    assert "RuntimeError" in line["exc_info"]
    assert "ana@example.com" not in line["exc_info"]


def test_only_celerys_copy_of_the_task_failure_is_dropped(
    json_logging: Callable[..., None], json_lines: JsonLineReader
) -> None:
    json_logging()
    json_logging()  # configuring twice must not matter
    trace = logging.getLogger("celery.app.trace")
    trace.error("Task failed", extra={"data": {"description": "raised unexpected"}})
    assert json_lines() == []
    trace.error("Process cleanup failed: %r", "x")
    trace.critical("Task failed", extra={"data": {"description": "INTERNAL ERROR"}})
    assert [line["level"] for line in json_lines()] == ["error", "critical"]


def test_a_failure_without_a_request_logs_the_id_and_invents_nothing(
    json_logging: Callable[..., None], json_lines: JsonLineReader
) -> None:
    # Celery's main process does this when the retry of a task could not be published.
    json_logging()
    app = Celery("test", set_as_current=False)

    @app.task(name="expire_reservation", shared=False)
    def task() -> None: ...

    assert task.request.id is None
    task_failure.send(sender=task, task_id="task-1", exception=Reject("no broker", requeue=False))
    [line] = json_lines()
    assert (line["event"], line["task_id"]) == ("task.failed", "task-1")
    assert line["task_name"] == "expire_reservation"
    assert not {"attempt", "queue", "max_retries", "correlation_id"} & line.keys()


def test_a_wrapped_third_party_exception_keeps_its_real_name(
    json_logging: Callable[..., None], json_lines: JsonLineReader
) -> None:
    json_logging()
    wrapped = UnpickleableExceptionWrapper("some.driver", "DriverError", ())
    task_failure.send(sender=_Task(), task_id="task-1", exception=wrapped)
    [line] = json_lines()
    assert line["exc_type"] == "DriverError"


@pytest.fixture
def _celery_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    # Celery reads its configuration when it runs the first task of the process.
    monkeypatch.setenv("TICKETLAB_RUNTIME", "local")
    set_required_env(monkeypatch)


class _Runtime:
    """A worker runtime whose service has already answered."""

    infrastructure = None

    def __init__(self, result: object) -> None:
        self._result = result

    def run(self, coroutine: Any) -> object:
        coroutine.close()
        return self._result


@pytest.mark.usefixtures("_celery_settings")
def test_a_sweep_that_fails_halfway_logs_what_it_sent_and_fails_once(
    json_logging: Callable[..., None],
    json_lines: JsonLineReader,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    json_logging()
    result = SweepResult(2, DependencyUnavailable(log_context={"dependency": "rabbitmq"}))
    monkeypatch.setattr(reservations, "current_runtime", lambda: _Runtime(result))
    assert reservations.sweep_expired_reservations.apply().state == "FAILURE"
    sent, failed = json_lines()
    assert (sent["event"], sent["level"], sent["count"]) == (
        "reservation.sweep_enqueued",
        "info",
        2,
    )
    assert (failed["event"], failed["level"]) == ("task.failed", "error")
    assert failed["exc_type"] == "DependencyUnavailable"


@pytest.mark.usefixtures("_celery_settings")
def test_a_reconcile_that_fails_halfway_logs_its_corrections_and_fails_once(
    json_logging: Callable[..., None],
    json_lines: JsonLineReader,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    json_logging()
    done = (StockCorrection(new_id(), 3), StockCorrection(new_id(), -2))
    result = ReconcileResult(done, DependencyUnavailable(log_context={"dependency": "redis"}))
    monkeypatch.setattr(stock, "current_runtime", lambda: _Runtime(result))
    assert stock.reconcile_stock.apply().state == "FAILURE"
    *corrections, failed = json_lines()
    assert [(c["event"], c["level"], c["ticket_type_id"], c["delta"]) for c in corrections] == [
        ("stock.drift_corrected", "warning", str(c.ticket_type_id), c.delta) for c in done
    ]
    assert (failed["event"], failed["level"]) == ("task.failed", "error")
    assert failed["exc_type"] == "DependencyUnavailable"
