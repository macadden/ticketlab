"""Per-process asyncio.Runner for Celery workers (ADR 0011), without a broker.

The real prefork worker is exercised in tests/integration/test_worker_noop.py.
"""

import asyncio
import contextvars
import os
from collections.abc import Iterator

import pytest
from celery import Task

from app.infrastructure.container import Infrastructure
from app.infrastructure.errors import ConfigurationError
from app.worker import runtime as worker_runtime
from tests.factories import make_settings, set_required_env


def _noop() -> Task:
    # Imported here, not at module level: pytest's collection reads attributes of module-level
    # objects, which would evaluate Celery's task proxy (and its lazy configuration) before the
    # fixture below has provided the environment.
    from app.worker.tasks.system import noop

    return noop


@pytest.fixture
def fresh_runtime(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    # Celery reads its lazy configuration from the environment the first time a task is used, as
    # the worker and API processes do; give this process the variables they always have.
    set_required_env(monkeypatch)
    monkeypatch.setenv("TICKETLAB_RUNTIME", "local")
    worker_runtime.stop_worker_runtime()
    yield
    worker_runtime.stop_worker_runtime()


def test_task_outside_a_started_worker_fails_closed(fresh_runtime: None) -> None:
    with pytest.raises(ConfigurationError):
        _noop().apply(throw=True)


def test_noop_runs_on_the_one_runner_loop_of_the_process(
    fresh_runtime: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    loops: list[asyncio.AbstractEventLoop] = []

    async def record_loop(self: Infrastructure) -> None:
        loops.append(asyncio.get_running_loop())

    monkeypatch.setattr(Infrastructure, "check_ready", record_loop)
    runtime = worker_runtime.start_worker_runtime(make_settings("local"))

    _noop().apply(throw=True)
    _noop().apply(throw=True)

    # Same loop for every task: one Runner per process, never asyncio.run() per task.
    assert len(loops) == 2
    assert loops[0] is loops[1] is runtime.runner.get_loop()
    # The engine was created inside that Runner by worker_process_init's start().
    assert runtime.infrastructure.resources.engine is not None


def test_start_is_idempotent_and_stop_closes_the_runner(fresh_runtime: None) -> None:
    first = worker_runtime.start_worker_runtime(make_settings("local"))
    assert worker_runtime.start_worker_runtime(make_settings("local")) is first
    worker_runtime.stop_worker_runtime()
    with pytest.raises(ConfigurationError):
        worker_runtime.current_runtime()
    coroutine = asyncio.sleep(0)
    with pytest.raises(RuntimeError):
        first.runner.run(coroutine)
    coroutine.close()


def test_tasks_do_not_share_context_variables(
    fresh_runtime: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker: contextvars.ContextVar[str] = contextvars.ContextVar("marker")
    runtime = worker_runtime.start_worker_runtime(make_settings("local"))

    async def set_marker() -> None:
        marker.set("set-by-first-task")

    async def read_marker() -> str | None:
        return marker.get(None)

    runtime.run(set_marker())
    assert runtime.run(read_marker()) is None
    # A value bound before the task (e.g. by a Celery signal) is visible inside it.
    token = marker.set("bound-before")
    try:
        assert runtime.run(read_marker()) == "bound-before"
    finally:
        marker.reset(token)


def test_partial_start_releases_resources_and_leaves_no_runtime(
    fresh_runtime: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed: list[bool] = []

    async def failing_start(self: Infrastructure) -> None:
        raise OSError("simulated")

    async def record_close(self: Infrastructure) -> None:
        closed.append(True)

    monkeypatch.setattr(Infrastructure, "start", failing_start)
    monkeypatch.setattr(Infrastructure, "aclose", record_close)
    with pytest.raises(OSError):
        worker_runtime.start_worker_runtime(make_settings("local"))
    assert closed == [True]
    with pytest.raises(ConfigurationError):
        worker_runtime.current_runtime()


def test_failed_worker_process_init_stops_the_child(
    fresh_runtime: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Celery's Signal.send swallows Exception from receivers; the child must exit instead of
    # taking tasks it can only fail.
    from celery.signals import worker_process_init

    from app.worker import celery_app as celery_module

    def boom(settings: object) -> None:
        raise OSError("simulated")

    monkeypatch.setattr(celery_module, "start_worker_runtime", boom)
    with pytest.raises(SystemExit) as caught:
        worker_process_init.send(sender=None)
    assert caught.value.code == celery_module.EXIT_RUNTIME_NOT_STARTED


def test_runtime_inherited_from_another_process_is_refused(
    fresh_runtime: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker_runtime.start_worker_runtime(make_settings("local"))
    real_pid = os.getpid()
    monkeypatch.setattr(worker_runtime.os, "getpid", lambda: real_pid + 1)
    with pytest.raises(ConfigurationError):
        worker_runtime.current_runtime()
    monkeypatch.setattr(worker_runtime.os, "getpid", lambda: real_pid)
