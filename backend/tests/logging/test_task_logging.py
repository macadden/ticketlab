"""Task context and outcome lines (docs/spec/14-logging.md, "Correlation" and "Workers"; S-26).

The real worker is exercised in tests/integration/test_dead_letter.py and test_lost_process.py.
"""

import json
import logging
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import billiard.util
import pytest
import structlog
from billiard.einfo import ExceptionInfo
from celery import Celery
from celery.exceptions import Reject, Retry, WorkerLostError
from celery.signals import task_failure, task_postrun, task_prerun, task_retry
from celery.utils.serialization import UnpickleableExceptionWrapper
from celery.worker.request import Request
from kombu import Message

from app.domain.errors import InvalidReservationTransition
from app.domain.ids import new_id
from app.infrastructure.errors import TransactionAborted
from app.ports.errors import CommitOutcomeUnknown, DependencyUnavailable
from app.services.recovery import ReconcileResult, StockCorrection, SweepResult
from app.worker import task_logging
from app.worker.tasks import payments, reservations, stock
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
    # Nothing is bound here, as in the main process, which retries the task of a lost process.
    assert (line["task_name"], line["task_id"]) == ("expire_reservation", "task-1")
    assert (line["queue"], line["attempt"], line["max_retries"]) == ("default", 2, 3)
    assert line["exc_type"] == "DependencyUnavailable"
    assert abs(line["countdown_s"] - expected) <= 1


@pytest.mark.parametrize("header", [None, "not-a-uuid\nforged line", str(new_id())])
def test_the_main_process_logs_the_correlation_id_of_the_message_or_none(
    json_logging: Callable[..., None], json_lines: JsonLineReader, header: str | None
) -> None:
    json_logging()
    task, lost = _Task(header), WorkerLostError("signal 9 (SIGKILL)")
    task_retry.send(sender=task, request=None, reason=Retry(exc=lost, when=4), einfo=None)
    task_failure.send(sender=task, task_id="task-1", exception=lost)
    valid = header if header and "\n" not in header else None
    assert [line.get("correlation_id") for line in json_lines()] == [valid, valid]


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


HANDLER_ERROR = "Task handler raised error: %r"


def test_only_the_handler_error_of_a_lost_process_is_dropped(
    json_logging: Callable[..., None], json_lines: JsonLineReader
) -> None:
    json_logging()
    json_logging()  # configuring twice must not matter
    request = logging.getLogger("celery.worker.request")
    lost = WorkerLostError("signal 9 (SIGKILL)")
    request.error(HANDLER_ERROR, lost, exc_info=lost)
    assert json_lines() == []
    request.error(HANDLER_ERROR, OSError("disk"), exc_info=OSError("disk"))
    request.error("Couldn't ack %r, reason:%r", 1, lost)
    lines = json_lines()
    assert [line["level"] for line in lines] == ["error", "error"]
    assert lines[0]["exc_type"] == "OSError"


def test_a_lost_process_whose_retry_cannot_be_sent_leaves_one_error(
    json_logging: Callable[..., None], json_lines: JsonLineReader
) -> None:
    """Celery's own failure code and a publish that fails: nothing listens on the broker's port."""
    json_logging()
    app = Celery("test", broker="amqp://127.0.0.1:1//", set_as_current=False)
    app.conf.update(
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        task_retry_on_worker_lost=True,
        task_ignore_result=True,
        task_publish_retry=False,
        broker_transport_options={"max_retries": 1, "interval_start": 0},
    )

    @app.task(name="lost_task", shared=False, max_retries=3, default_retry_delay=4)
    def task() -> None: ...

    app.finalize()
    rejected: list[bool] = []
    message = Message(
        body=b"[[], {}, {}]",
        content_type="application/json",
        content_encoding="utf-8",
        headers={"id": "task-1", "task": task.name, "retries": 0, "ignore_result": True},
        delivery_info={"exchange": "default", "routing_key": "default"},
        properties={},
    )
    request = Request(
        message,
        app=app,
        task=task,
        decoded=True,
        body=[[], {}, {}],
        headers=message.headers,
        on_reject=lambda _logger, _errors, requeue: rejected.append(requeue),
    )
    try:
        raise WorkerLostError("Worker exited prematurely: signal 9 (SIGKILL) Job: 0.")
    except WorkerLostError:
        request.on_failure(ExceptionInfo())
    assert rejected == [True]  # requeued, so nothing counted this run (ADR 0020)
    [error] = [line for line in json_lines() if line["level"] in {"error", "critical"}]
    assert error["event"].startswith("Failed to retry task lost_task[task-1]")


def test_a_pool_process_that_exits_is_a_warning_in_the_log_format(
    json_logging: Callable[..., None],
    capsys: pytest.CaptureFixture[str],
) -> None:
    json_logging()
    json_logging()  # one handler, not two
    pool = billiard.util.get_logger()  # turns propagation off, as the pool does on its first line
    pool.error("Process %r pid:%r exited with %r", "ForkPoolWorker-1", 8, "signal 9 (SIGKILL)")
    try:
        raise OSError("broken pipe for ana@example.com")
    except OSError as exc:
        pool.error("Thread %r crashed: %r", "ResultHandler", exc, exc_info=True)
    pool.info("child process 9 calling self.run()")
    written = capsys.readouterr()
    assert written.err == ""
    exited, crashed = [json.loads(line) for line in written.out.splitlines()]
    assert (exited["level"], crashed["level"]) == ("warning", "error")
    assert "signal 9 (SIGKILL)" in exited["event"]
    assert "OSError" in crashed["exc_info"]
    assert "ana@example.com" not in written.out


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
@pytest.mark.parametrize(
    ("module", "task", "event"),
    [
        (reservations, "sweep_expired_reservations", "reservation.sweep_enqueued"),
        (payments, "sweep_unapplied_payments", "payment.sweep_enqueued"),
    ],
)
def test_a_sweep_that_fails_halfway_logs_what_it_sent_and_fails_once(
    json_logging: Callable[..., None],
    json_lines: JsonLineReader,
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    task: str,
    event: str,
) -> None:
    json_logging()
    result = SweepResult(2, DependencyUnavailable(log_context={"dependency": "rabbitmq"}))
    monkeypatch.setattr(module, "current_runtime", lambda: _Runtime(result))
    assert getattr(module, task).apply().state == "FAILURE"
    sent, failed = json_lines()
    assert (sent["event"], sent["level"], sent["count"]) == (event, "info", 2)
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


class _FailingRuntime(_Runtime):
    def run(self, coroutine: Any) -> object:
        coroutine.close()
        raise self._result  # type: ignore[misc]


@pytest.mark.usefixtures("_celery_settings")
@pytest.mark.parametrize(
    "bug", [InvalidReservationTransition(), RuntimeError("units that are not held")]
)
def test_a_bug_in_process_payment_fails_the_task_and_is_not_retried(
    json_logging: Callable[..., None],
    json_lines: JsonLineReader,
    monkeypatch: pytest.MonkeyPatch,
    bug: Exception,
) -> None:
    # Elsewhere the first one is a refusal a client may see. Here it must never look like a noop.
    json_logging()
    monkeypatch.setattr(payments, "current_runtime", lambda: _FailingRuntime(bug))
    assert payments.process_payment.apply(args=[str(new_id())]).state == "FAILURE"
    [failed] = json_lines()
    assert (failed["event"], failed["level"]) == ("task.failed", "error")
    assert failed["exc_type"] == type(bug).__name__


@pytest.mark.usefixtures("_celery_settings")
@pytest.mark.parametrize("error", [DependencyUnavailable, CommitOutcomeUnknown, TransactionAborted])
def test_process_payment_is_retried_three_times_when_postgresql_fails(
    json_logging: Callable[..., None],
    json_lines: JsonLineReader,
    monkeypatch: pytest.MonkeyPatch,
    error: type[DependencyUnavailable],
) -> None:
    # Without the retry a paid order would go to dead_letter at the first short outage.
    json_logging()
    failure = error(log_context={"dependency": "postgres"})
    monkeypatch.setattr(payments, "current_runtime", lambda: _FailingRuntime(failure))
    assert payments.process_payment.apply(args=[str(new_id())]).state == "FAILURE"
    lines = json_lines()
    retries = [line for line in lines if line["event"] == "task.retry_scheduled"]
    assert [line["attempt"] for line in retries] == [1, 2, 3]
    assert {line["exc_type"] for line in retries} == {error.__name__}
    assert "task.failed" in {line["event"] for line in lines}
