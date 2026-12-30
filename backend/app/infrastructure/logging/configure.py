"""structlog configuration (docs/spec/14-logging.md, "Implementation"; ADR 0009).

configure_logging() runs once per process: in the FastAPI app factory and in Celery's setup_logging
signal. structlog renders through the standard logging module, and ProcessorFormatter sends
third-party records (uvicorn, Celery, SQLAlchemy, botocore) through the same chain, so every line
is filtered, redacted, sanitised and rendered the same way (S-26).
"""

import logging
import sys
from collections.abc import Iterable, Sequence
from typing import Any, TextIO, override

import structlog
from celery.exceptions import WorkerLostError
from structlog.typing import Processor

from app.infrastructure.errors import ConfigurationError
from app.infrastructure.logging.processors import (
    MAX_LINE_CHARS,
    AddServiceFields,
    EventDict,
    FilterAllowedKeys,
    Redact,
    add_timestamp,
    format_exception,
    minimal_line,
    normalise_logger_name,
    sanitize,
)
from app.infrastructure.settings import Settings

# Third-party levels (14-logging.md): their DEBUG and INFO lines can contain SQL parameters,
# signed URLs or headers. uvicorn.access is replaced by ticketlab.access (RequestContextMiddleware).
THIRD_PARTY_LEVELS: dict[str, int] = {
    "sqlalchemy.engine": logging.WARNING,
    "botocore": logging.WARNING,
    "boto3": logging.WARNING,
    "urllib3": logging.WARNING,
    "httpx": logging.WARNING,
    "httpcore": logging.WARNING,
    "kombu": logging.WARNING,
    "celery": logging.INFO,
    # Its INFO line ("Task ... succeeded in Xs: <repr(return value)>") is free text; TicketLab
    # writes its own task.succeeded line instead.
    "celery.app.trace": logging.WARNING,
    # billiard, Celery's process pool: its INFO lines announce every child.
    "multiprocessing": logging.WARNING,
}
# Description Celery gives an ordinary task failure (celery/app/trace.py, log_policy_unexpected).
_TASK_FAILURE = "raised unexpected"


def drop_celery_task_failure(record: logging.LogRecord) -> bool:
    """Filter of `celery.app.trace`: drop its own line for a failed task.

    TicketLab logs that failure once, as task.failed (app/worker/task_logging.py). Every other
    record passes: internal errors and failures of Celery's own cleanup are logged nowhere else.
    """
    data = getattr(record, "data", None)
    return not (isinstance(data, dict) and data.get("description") == _TASK_FAILURE)


# celery/worker/request.py (Request.on_failure) and billiard/pool.py (Pool._join_exited_workers).
_HANDLER_ERROR = "Task handler raised error: %r"
_PROCESS_EXIT = "Process %r pid:%r exited with %r"


def drop_celery_lost_process(record: logging.LogRecord) -> bool:
    """Filter of `celery.worker.request`: drop its line for a lost process, and only that.

    task.failed already reports it or, when its retry could not be sent, Celery's own "Failed to
    retry task". The same message with another exception is logged nowhere else, so it passes.
    """
    args = record.args
    return not (
        record.msg == _HANDLER_ERROR
        and isinstance(args, tuple)
        and len(args) == 1
        and isinstance(args[0], WorkerLostError)
    )


def lower_process_exit(record: logging.LogRecord) -> bool:
    """Filter of `multiprocessing`: a pool process that exited is a WARNING.

    The ERROR, if any, is the one of its task. The line stays because it has the signal, and it is
    the only one when a process dies without a task. Other billiard errors keep their level.
    """
    if record.msg == _PROCESS_EXIT:
        record.levelno, record.levelname = logging.WARNING, "WARNING"
    return True


# Loggers that libraries give their own handlers; they must propagate to the root handler instead.
_PROPAGATING = ("uvicorn", "uvicorn.error", "celery", "celery.task", "celery.redirected")


class _StdoutHandler(logging.StreamHandler[TextIO]):
    """Write to the current sys.stdout (resolved per record, so test capture sees every line)."""

    def __init__(self) -> None:
        super().__init__(sys.stdout)

    @property
    def stream(self) -> TextIO:
        return sys.stdout

    @stream.setter
    def stream(self, _value: TextIO) -> None:
        pass


class _FailSafeRenderer:
    """Run the final processors; a failure yields the minimal line instead of an exception.

    With log_strict=True (tests only; AwsInfrastructure refuses it) the failure propagates so the
    test suite sees it (14-logging.md, "Logging must never break a request"; approved 2026-12-20).
    """

    def __init__(self, processors: Sequence[Processor], *, redact: Redact, strict: bool) -> None:
        self._processors = processors
        self._redact = redact
        self._strict = strict

    def __call__(self, logger: Any, method: str, event_dict: EventDict) -> str:
        snapshot = dict(event_dict)
        try:
            result: Any = event_dict
            for processor in self._processors:
                result = processor(logger, method, result)
            if not isinstance(result, str) or len(result) > MAX_LINE_CHARS:
                return minimal_line(snapshot, self._redact)
            return result
        except Exception:
            if self._strict:
                raise
            return minimal_line(snapshot, self._redact)


class _TicketLabFormatter(structlog.stdlib.ProcessorFormatter):
    @override
    def format(self, record: logging.LogRecord) -> str:
        # Defence in depth: never let the stdlib "--- Logging error ---" path print the raw
        # record (it would hold unredacted values) when a formatter step fails.
        try:
            return super().format(record)
        except Exception:
            if getattr(self, "_ticketlab_strict", False):
                raise
            return '{"event": "[unrenderable]"}'


def known_secrets(settings: Settings) -> list[str]:
    """Secret values this process holds, redacted wherever they appear (S-26)."""
    secrets = [
        settings.db_app_password,
        settings.redis_password,
        settings.rabbitmq_password,
        settings.identity_pepper,
        *settings.origin_verify_secret,
    ]
    secrets += [s for s in (settings.db_migrator_password, settings.jwt_dev_secret) if s]
    return [secret.get_secret_value() for secret in secrets]


def build_formatter(settings: Settings, *, secrets: Iterable[str] = ()) -> logging.Formatter:
    strict = settings.log_strict
    redact = Redact([*known_secrets(settings), *secrets])
    pre_chain: list[Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        add_timestamp,
        AddServiceFields(
            service=settings.service_name, env=settings.runtime, version=settings.app_version
        ),
        normalise_logger_name,
        FilterAllowedKeys(strict=strict),
    ]
    renderer: Processor = (
        structlog.processors.JSONRenderer()
        if settings.log_format == "json"
        # Not ConsoleRenderer: it re-renders exc_info from sys.exc_info() on extra lines, which
        # would bypass redact and sanitize. key=value keeps one line per record.
        else structlog.processors.KeyValueRenderer(
            key_order=["timestamp", "level", "event", "logger"], drop_missing=True
        )
    )
    final = _FailSafeRenderer(
        [
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            format_exception,
            redact,
            sanitize,
            renderer,
        ],
        redact=redact,
        strict=strict,
    )
    formatter = _TicketLabFormatter(foreign_pre_chain=pre_chain, processors=[final])
    formatter._ticketlab_strict = strict  # type: ignore[attr-defined]
    return formatter


def refuse_unsafe_logging(settings: Settings) -> None:
    """Fail closed in aws on DEBUG, the console format or log_strict (14-logging.md; S-26, S-27).

    DEBUG lines may carry details that INFO never does, the console format is not machine-readable
    for CloudWatch metric filters, and log_strict would turn an unknown log key into an exception.
    Called by configure_logging, so every aws entry point (API, worker, Beat) refuses before it
    logs anything, and by AwsInfrastructure.
    """
    if settings.runtime != "aws":
        return
    if settings.log_level == "DEBUG":
        raise ConfigurationError(log_context={"reason": "log_level_debug_in_aws"})
    if settings.log_format != "json":
        raise ConfigurationError(log_context={"reason": "log_format_not_json_in_aws"})
    if settings.log_strict:
        raise ConfigurationError(log_context={"reason": "log_strict_in_aws"})


def configure_logging(settings: Settings, *, secrets: Iterable[str] = ()) -> None:
    """Configure structlog and the standard logging tree for this process."""
    refuse_unsafe_logging(settings)
    # A failing handler must not make the stdlib print the raw record (with unredacted values)
    # to stderr through Handler.handleError (S-26).
    logging.raiseExceptions = False
    handler = _StdoutHandler()
    handler.setFormatter(build_formatter(settings, secrets=secrets))

    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(settings.log_level)

    for name in _PROPAGATING:
        library_logger = logging.getLogger(name)
        library_logger.handlers.clear()
        library_logger.propagate = True
    access = logging.getLogger("uvicorn.access")
    access.handlers.clear()
    access.propagate = False
    access.disabled = True
    for name, level in THIRD_PARTY_LEVELS.items():
        logging.getLogger(name).setLevel(max(level, logging.getLevelName(settings.log_level)))
    # Adding the same function twice is a no-op.
    logging.getLogger("celery.app.trace").addFilter(drop_celery_task_failure)
    logging.getLogger("celery.worker.request").addFilter(drop_celery_lost_process)
    # The handler goes on the logger itself: billiard turns propagation off when it first uses it,
    # and without a handler Python prints its records to stderr, unformatted and unredacted (S-26).
    pool = logging.getLogger("multiprocessing")
    pool.handlers[:] = [handler]
    pool.propagate = False
    pool.addFilter(lower_process_exit)

    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.stdlib.filter_by_level,
            structlog.stdlib.add_log_level,
            structlog.stdlib.add_logger_name,
            add_timestamp,
            AddServiceFields(
                service=settings.service_name, env=settings.runtime, version=settings.app_version
            ),
            normalise_logger_name,
            # In the caller's chain, so with log_strict=True an unknown key raises into the test.
            FilterAllowedKeys(strict=settings.log_strict),
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=False,
    )
