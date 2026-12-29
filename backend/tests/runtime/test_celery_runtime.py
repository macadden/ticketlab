"""Guard R-01 (docs/spec/13-runtime.md): Celery tasks register, route and resolve their hints.

The real prefork worker runs are tests/integration/test_worker_noop.py (noop, ADR 0011) and
test_expiry_worker.py (expire_reservation); test_periodic_worker.py runs the Beat tasks.
"""

import inspect
import typing

import pytest

from tests.factories import set_required_env

pytestmark = pytest.mark.runtime

# Mirrors the rows of the Tasks table in docs/spec/05-async.md implemented so far.
SPEC_TASKS = {
    "noop": "default",
    "expire_reservation": "default",
    "sweep_expired_reservations": "periodic",
    "reconcile_stock": "periodic",
}


@pytest.fixture(autouse=True)
def _celery_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # Celery evaluates its lazy configuration from the environment on first use.
    set_required_env(monkeypatch)
    monkeypatch.setenv("TICKETLAB_RUNTIME", "local")


@pytest.mark.parametrize(("name", "queue"), sorted(SPEC_TASKS.items()))
def test_task_is_registered_on_its_queue(name: str, queue: str) -> None:
    from app.worker.celery_app import celery_app

    assert name in celery_app.tasks
    route = celery_app.amqp.router.route({}, name)
    assert route["queue"].name == queue


@pytest.mark.parametrize("name", sorted(SPEC_TASKS))
def test_task_signature_and_hints_resolve(name: str) -> None:
    from app.worker.celery_app import celery_app

    task = celery_app.tasks[name]
    inspect.signature(task.run)
    typing.get_type_hints(task.run)


def test_no_unlisted_ticketlab_tasks() -> None:
    from app.worker.celery_app import celery_app

    ours = {name for name in celery_app.tasks if not name.startswith("celery.")}
    assert ours == set(SPEC_TASKS)
