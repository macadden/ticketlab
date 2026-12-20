"""Celery application `ticketlab` (docs/spec/05-async.md).

The Celery object must live at module level for the CLI (`celery -A app.worker.celery_app`) and the
task decorators. Its configuration is a lazy promise (add_defaults with a callable): Settings, and
the broker password in it, are read only when Celery first needs the configuration, never at import.
Queue declarations with x-dead-letter-exchange=dlx arrive with the business tasks on Day 3.
"""

from typing import Any

import structlog
from celery import Celery
from celery.signals import setup_logging, worker_process_init, worker_process_shutdown

from app.domain.errors import TicketLabError
from app.infrastructure.broker import broker_url, result_backend_url
from app.infrastructure.errors import ConfigurationError
from app.infrastructure.logging import LogEvent, configure_logging
from app.infrastructure.logging.handled import log_handled_error
from app.infrastructure.logging.startup import exit_on_configuration_error
from app.infrastructure.settings import Settings, load_settings
from app.worker.runtime import start_worker_runtime, stop_worker_runtime

log = structlog.get_logger(__name__)

DEFAULT_QUEUE = "default"
# sysexits EX_CONFIG: the child could not build its runtime and must not take tasks.
EXIT_RUNTIME_NOT_STARTED = 78


def celery_config(settings: Settings) -> dict[str, Any]:
    return {
        "broker_url": broker_url(settings),
        "result_backend": result_backend_url(settings),
        "task_serializer": "json",
        "result_serializer": "json",
        "accept_content": ["json"],
        "task_acks_late": True,
        "task_reject_on_worker_lost": True,
        "task_acks_on_failure_or_timeout": False,
        "worker_prefetch_multiplier": 1,
        "worker_hijack_root_logger": False,
        "task_ignore_result": True,
        "timezone": "UTC",
        "enable_utc": True,
        "task_default_queue": DEFAULT_QUEUE,
        "broker_connection_retry_on_startup": True,
        # RabbitMQ 4 denies transient non-exclusive queues (deprecated feature
        # transient_nonexcl_queues); Celery's remote-control and event queues are transient, so
        # they are declared exclusive to their connection (05-async.md).
        "control_queue_exclusive": True,
        "event_queue_exclusive": True,
    }


celery_app = Celery("ticketlab", include=["app.worker.tasks.system"])
celery_app.add_defaults(lambda: celery_config(load_settings()))


@setup_logging.connect
def _on_setup_logging(**_: object) -> None:
    # Connecting this signal stops Celery from configuring logging itself; worker and Beat lines
    # go through the TicketLab chain (14-logging.md, "Implementation"). Runs in the main process,
    # before the prefork children are created, so they inherit the configuration.
    settings: Settings | None = None
    try:
        settings = load_settings()
        configure_logging(settings)
    except ConfigurationError as exc:
        exit_on_configuration_error(exc, settings)
    except Exception as exc:  # noqa: BLE001 - last-resort boundary (S-26, S-27)
        # Signal.send would swallow it and leave logging unconfigured (no allow-list, no
        # redaction), so the process exits instead.
        exit_on_configuration_error(
            ConfigurationError(log_context={"reason": "logging_setup_failed"}), settings, cause=exc
        )


@worker_process_init.connect
def _on_worker_process_init(**_: object) -> None:
    # Fail closed. Celery's Signal.send swallows any Exception raised by a receiver, which would
    # leave a child that accepts tasks and fails every one of them (draining queues into
    # dead_letter). SystemExit is not swallowed: the child exits before taking a task, its
    # prefetched messages stay unacked, and the parent respawns it.
    # The exit sits in `finally`, so it happens even if the log call itself raises.
    try:
        start_worker_runtime(load_settings())
    except TicketLabError as exc:  # last-resort boundary for this process: logged once here
        try:
            log_handled_error(exc)
        finally:
            raise SystemExit(EXIT_RUNTIME_NOT_STARTED) from exc
    except Exception as exc:  # noqa: BLE001 - last-resort boundary: logged once here
        try:
            log.exception(LogEvent.ERROR_UNHANDLED, outcome="error")
        finally:
            raise SystemExit(EXIT_RUNTIME_NOT_STARTED) from exc


@worker_process_shutdown.connect
def _on_worker_process_shutdown(**_: object) -> None:
    stop_worker_runtime()
