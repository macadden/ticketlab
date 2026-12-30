"""Test-only tasks, mounted into the worker container by test_dead_letter.py,
test_lost_process.py and test_worker_memory_alarm.py. Never in app/."""

import os
import signal

import structlog
from celery import Task

from app.infrastructure.celery_config import LOST_PROCESS_DELAY_S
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
    default_retry_delay=LOST_PROCESS_DELAY_S,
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
    default_retry_delay=LOST_PROCESS_DELAY_S,
)
def probe_fails_once(self: Task[..., None]) -> None:
    if not self.request.retries:
        raise DependencyUnavailable(log_context={"dependency": "redis"})
    log.info(LogEvent.TASK_SUCCEEDED, outcome="success")


def _die(name: str) -> None:
    # One byte per run, written before the kill: the log cannot count a run that leaves no line.
    fd = os.open(f"/tmp/{name}", os.O_CREAT | os.O_APPEND | os.O_WRONLY)
    os.write(fd, b"x")
    os.close(fd)
    os.kill(os.getpid(), signal.SIGKILL)


@celery_app.task(name="probe_dies", max_retries=3, default_retry_delay=LOST_PROCESS_DELAY_S)
def probe_dies() -> None:
    _die("probe_dies")


@celery_app.task(
    name="probe_periodic_dies", max_retries=0, default_retry_delay=LOST_PROCESS_DELAY_S
)
def probe_periodic_dies() -> None:
    _die("probe_periodic_dies")
