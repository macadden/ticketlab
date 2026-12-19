"""Celery application `ticketlab` (docs/spec/05-async.md).

The Celery object must live at module level for the CLI (`celery -A app.worker.celery_app`) and the
task decorators. Its configuration is a lazy promise (add_defaults with a callable): Settings, and
the broker password in it, are read only when Celery first needs the configuration, never at import.
Queue declarations with x-dead-letter-exchange=dlx arrive with the business tasks on Day 3.
"""

from typing import Any

from celery import Celery
from celery.signals import worker_process_init, worker_process_shutdown

from app.infrastructure.broker import broker_url, result_backend_url
from app.infrastructure.settings import Settings, load_settings
from app.worker.runtime import start_worker_runtime, stop_worker_runtime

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


@worker_process_init.connect
def _on_worker_process_init(**_: object) -> None:
    # Fail closed. Celery's Signal.send swallows any Exception raised by a receiver, which would
    # leave a child that accepts tasks and fails every one of them (draining queues into
    # dead_letter). SystemExit is not swallowed: the child exits before taking a task, its
    # prefetched messages stay unacked, and the parent respawns it. Logged in Day 1C.
    try:
        start_worker_runtime(load_settings())
    except Exception as exc:  # last-resort boundary for this process
        raise SystemExit(EXIT_RUNTIME_NOT_STARTED) from exc


@worker_process_shutdown.connect
def _on_worker_process_shutdown(**_: object) -> None:
    stop_worker_runtime()
