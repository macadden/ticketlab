"""Test-only tasks, mounted into the worker container by test_dead_letter.py. Never in app/."""

from app.ports.errors import DependencyUnavailable
from app.worker.celery_app import celery_app


@celery_app.task(
    name="probe_always_failing",
    autoretry_for=(DependencyUnavailable,),
    max_retries=1,
    retry_backoff=True,
    retry_jitter=False,
)
def probe_always_failing() -> None:
    raise DependencyUnavailable(log_context={"dependency": "redis"})
