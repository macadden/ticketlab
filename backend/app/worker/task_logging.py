"""Log context and outcome lines of every task (docs/spec/14-logging.md; S-16, S-26).

Celery signals, connected when app.worker.celery_app is imported. task_success is not used: the
task's service knows whether it changed something (task.succeeded) or not (task.noop).
"""

import time
import uuid
from datetime import UTC, datetime
from numbers import Real
from typing import Any

import structlog
from celery import Task
from celery.exceptions import Retry
from celery.signals import task_failure, task_postrun, task_prerun, task_retry
from celery.utils.serialization import UnpickleableExceptionWrapper

from app.domain.ids import new_id, parse_id
from app.infrastructure.celery_config import CORRELATION_HEADER
from app.infrastructure.logging import LogEvent

log = structlog.get_logger(__name__)


def _correlation_id(task: Task[..., Any]) -> uuid.UUID | None:
    """The id of the request that started the chain, or None if it is missing or not a UUID."""
    value = getattr(task.request, CORRELATION_HEADER, None)
    if isinstance(value, str):
        try:
            return parse_id(value)
        except ValueError:
            pass  # not ours: it must not reach a log line (CWE-117)
    return None


def _task_fields(task: Task[..., Any]) -> dict[str, str | int]:
    request = task.request
    fields: dict[str, str | int] = {
        "task_name": str(task.name),
        "task_id": str(request.id),
        "attempt": (request.retries or 0) + 1,
    }
    queue = (request.delivery_info or {}).get("routing_key")
    if queue is not None:
        fields["queue"] = str(queue)
    if task.max_retries is not None:
        fields["max_retries"] = task.max_retries
    return fields


def _signal_fields(task: Task[..., Any]) -> dict[str, str | int]:
    """The fields of a line that may come from the worker's main process, where nothing is bound.

    Celery handles a lost process there. A Beat task has no header: the id its run made died with
    the process, and none is made up for it.
    """
    fields = _task_fields(task)
    correlation_id = _correlation_id(task)
    if correlation_id is not None:
        fields["correlation_id"] = str(correlation_id)
    return fields


def log_outcome(*, changed: bool, started: float) -> None:
    """The last line of a task that ended well; `started` comes from time.perf_counter()."""
    duration_ms = round((time.perf_counter() - started) * 1000, 1)
    if changed:
        log.info(LogEvent.TASK_SUCCEEDED, outcome="success", duration_ms=duration_ms)
    else:
        log.info(LogEvent.TASK_NOOP, outcome="success", duration_ms=duration_ms)


@task_prerun.connect
def _bind_context(task: Task[..., Any], **_: object) -> None:
    correlation_id = _correlation_id(task) or new_id()
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(correlation_id=str(correlation_id), **_task_fields(task))


@task_postrun.connect
def _clear_context(**_: object) -> None:
    structlog.contextvars.clear_contextvars()


def _countdown_s(when: Real | datetime | None) -> int:
    if when is None:
        return 0
    if isinstance(when, datetime):
        return max(0, round((when - datetime.now(UTC)).total_seconds()))
    return max(0, round(float(when)))


def _exc_type(exc: BaseException | None) -> str:
    # Celery replaces a third-party exception it cannot pickle with a wrapper that names it.
    if isinstance(exc, UnpickleableExceptionWrapper):
        return str(exc.exc_cls_name)
    return type(exc).__name__


@task_retry.connect
def _log_retry(sender: Task[..., Any], reason: Retry, **_: object) -> None:
    log.warning(
        LogEvent.TASK_RETRY_SCHEDULED,
        outcome="failure",
        countdown_s=_countdown_s(reason.when),
        exc_type=_exc_type(reason.exc),
        **_signal_fields(sender),
    )


@task_failure.connect
def _log_failure(
    sender: Task[..., Any], task_id: str, exception: BaseException, **_: object
) -> None:
    # Last-resort handler of the worker (15-errors.md, principle 8). The fields are passed again
    # because Celery also sends this signal from the main process, where no context is bound and
    # sometimes no request either (a retry it could not publish): then only the name and the id
    # are known, and nothing is made up for the rest.
    fields = {"task_name": str(sender.name), "task_id": task_id}
    log.error(
        LogEvent.TASK_FAILED,
        outcome="error",
        exc_type=_exc_type(exception),
        exc_info=exception,
        **(_signal_fields(sender) if sender.request.id is not None else fields),
    )
