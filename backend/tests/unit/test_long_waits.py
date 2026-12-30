"""No message on a work queue waits in the worker for long (05-async.md, "Waiting"; ADR 0016).

RabbitMQ 4 no longer lets Celery raise the prefetch for a waiting message, so each one takes a
worker process out of service until it is due.
"""

import ast
import inspect
import math
import typing
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from celery import Task

import app.worker
from app.adapters.celery_task_dispatcher import CeleryTaskDispatcher
from app.domain.ids import new_id
from app.infrastructure.celery_config import (
    MAX_COUNTDOWN_S,
    create_producer_app,
    task_queues,
    wait_queues,
)
from app.ports.tasks import TaskDispatcher
from tests.factories import make_settings, set_required_env

VALUES: dict[Any, Any] = {uuid.UUID: new_id()}
DELAYS_S = [0, 1, 17, 30, 569, 600, 3600]
WORKER_SOURCES = [path.read_text() for path in Path(app.worker.__file__).parent.rglob("*.py")]
METHODS = [name for name in vars(TaskDispatcher) if not name.startswith("_")]


class _Sent(list[dict[str, Any]]):
    def __call__(self, name: str, **options: Any) -> None:
        self.append(options)


@pytest.fixture
async def sent(monkeypatch: pytest.MonkeyPatch) -> Any:
    producer = create_producer_app(make_settings("local"))
    sent = _Sent()
    monkeypatch.setattr(producer, "send_task", sent)
    dispatcher = CeleryTaskDispatcher(producer)
    yield dispatcher, sent
    await dispatcher.aclose()


@pytest.mark.parametrize("seconds", DELAYS_S)
@pytest.mark.parametrize("method", METHODS)
async def test_no_dispatcher_method_leaves_a_long_wait_to_the_worker(
    sent: tuple[CeleryTaskDispatcher, _Sent], method: str, seconds: int
) -> None:
    dispatcher, messages = sent
    call = getattr(dispatcher, method)
    hints = typing.get_type_hints(call)
    # An argument of another type needs a value here, so a new method cannot skip this test.
    known = VALUES | {timedelta: timedelta(seconds=seconds)}
    values = {name: known[hints[name]] for name in inspect.signature(call).parameters}
    await call(**values)
    [options] = messages
    assert options.get("eta") is None
    assert (options.get("countdown") or 0) <= MAX_COUNTDOWN_S
    # A TTL per message would let a short one wait behind long ones.
    assert "expiration" not in options


@pytest.mark.parametrize(
    ("seconds", "queue"),
    [
        (-5, "default"),
        (0, "default"),
        (0.001, "expiry_tick"),
        (570, "expiry_tick"),
        (570.001, "expiry_wait"),
        (600, "expiry_wait"),
    ],
)
async def test_the_delay_chooses_the_queue(
    sent: tuple[CeleryTaskDispatcher, _Sent], seconds: float, queue: str
) -> None:
    dispatcher, messages = sent
    await dispatcher.expire_reservation(new_id(), delay=timedelta(seconds=seconds))
    assert messages[0]["queue"].name == queue
    assert "default" in {declared.name for declared in messages[0]["declare"]}


def _automatic_wait_s(task: Any) -> float:
    if not getattr(task, "autoretry_for", ()):
        return 0
    factor = float(getattr(task, "retry_backoff", False))
    if not factor:
        return float(task.default_retry_delay)  # 180 s unless the task sets it
    ceiling = float(getattr(task, "retry_backoff_max", 600))  # Celery's default
    if task.max_retries is None:
        return ceiling
    return min(ceiling, max(1.0, factor) * 2 ** (task.max_retries - 1))


def _manual_waits_s(source: str, default_delay: float) -> list[float]:
    """The wait of every `<task>.retry(...)` call: infinite unless it can be read here."""
    waits = []
    for node in ast.walk(ast.parse(source)):
        if not (isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "retry"):
            continue
        options = {keyword.arg: keyword.value for keyword in node.keywords}
        if None in options or "eta" in options:  # **options, or a date
            waits.append(math.inf)
        elif "countdown" not in options:
            waits.append(default_delay)
        elif isinstance(value := options["countdown"], ast.Constant):
            waits.append(float(value.value))  # type: ignore[arg-type]
        elif isinstance(value, ast.Name) and value.id == "MAX_COUNTDOWN_S":
            waits.append(MAX_COUNTDOWN_S)
        else:
            waits.append(math.inf)
    return waits


def _longest_retry_wait_s(task: Any) -> float:
    # All of app/worker, so a retry inside a helper counts too, whatever module it is in.
    delay = float(task.default_retry_delay)
    manual = [wait for source in WORKER_SOURCES for wait in _manual_waits_s(source, delay)]
    # `delay` counts even if nothing retries by hand: a lost process waits it (ADR 0020).
    return max(_automatic_wait_s(task), delay, *manual)


def test_no_task_waits_long_between_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    set_required_env(monkeypatch)
    monkeypatch.setenv("TICKETLAB_RUNTIME", "local")
    from app.worker.celery_app import celery_app

    celery_app.loader.import_default_modules()
    ours = [name for name in celery_app.tasks if not name.startswith("celery.")]
    waits = {name: _longest_retry_wait_s(celery_app.tasks[name]) for name in ours}
    # The third retry: the helper reads the real policy.
    assert _automatic_wait_s(celery_app.tasks["expire_reservation"]) == 4
    assert {celery_app.tasks[name].default_retry_delay for name in ours} == {4}
    assert {name: wait for name, wait in waits.items() if wait > MAX_COUNTDOWN_S} == {}


def test_the_check_sees_celerys_long_defaults() -> None:
    class Plain(Task):  # type: ignore[type-arg]
        autoretry_for = (OSError,)

    class Backoff(Plain):
        retry_backoff = True
        max_retries = 12

    assert _automatic_wait_s(Plain) == 180
    assert _longest_retry_wait_s(Task) == 180  # retries nothing, but its process can die
    assert _automatic_wait_s(Backoff) == 600


@pytest.mark.parametrize(
    ("call", "wait"),
    [
        ("self.retry(exc=exc)", 180),  # Celery's default_retry_delay
        ("self.retry(exc=exc, countdown=60)", 60),
        ("self.retry(countdown=delay)", math.inf),
        ("self.retry(eta=tomorrow)", math.inf),
        ("self.retry(**options)", math.inf),
        ("current_task.retry(countdown=5)", 5),
        ("self.retry(countdown=MAX_COUNTDOWN_S)", MAX_COUNTDOWN_S),
    ],
)
def test_the_check_sees_manual_retries(call: str, wait: float) -> None:
    source = (
        f"def task(self):\n    try:\n        work()\n    except OSError as exc:\n        {call}\n"
    )
    assert _manual_waits_s(source, Task.default_retry_delay) == [wait]


def test_no_worker_consumes_the_wait_queues() -> None:
    # A worker started without -Q consumes all of task_queues.
    assert not {q.name for q in wait_queues()} & {q.name for q in task_queues()}
