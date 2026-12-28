"""Test-only tasks, mounted into the worker container by test_dead_letter.py and
test_worker_memory_alarm.py. Never in app/."""

import structlog
from celery import Task

from app.infrastructure.logging import LogEvent
from app.ports.errors import DependencyUnavailable
from app.worker.celery_app import celery_app

log = structlog.get_logger("app.tests.probe")


@celery_app.task(
    name="probe_always_failing",
    autoretry_for=(DependencyUnavailable,),
    max_retries=1,
    retry_backoff=True,
    retry_jitter=False,
)
def probe_always_failing() -> None:
    raise DependencyUnavailable(log_context={"dependency": "redis"})


@celery_app.task(
    name="probe_fails_once",
    bind=True,
    autoretry_for=(DependencyUnavailable,),
    max_retries=3,
    retry_backoff=True,
    retry_jitter=False,
)
def probe_fails_once(self: Task[..., None]) -> None:
    if not self.request.retries:
        raise DependencyUnavailable(log_context={"dependency": "redis"})
    log.info(LogEvent.TASK_SUCCEEDED, outcome="success")
