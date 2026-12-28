"""Queues, routing and configuration shared by the Celery worker and the producer.

docs/spec/05-async.md is the reference and ADR 0015 the decision. Both sides declare a queue with
the same arguments because both read them here: RabbitMQ refuses to redeclare it otherwise
(406 PRECONDITION_FAILED).
"""

from typing import Any

from celery import Celery
from kombu import Exchange, Queue

from app.infrastructure.broker import broker_url, result_backend_url
from app.infrastructure.settings import Settings

DEFAULT_QUEUE = "default"
QUEUE_NAMES = (DEFAULT_QUEUE, "payments", "tickets")
DEAD_LETTER_EXCHANGE = "dlx"
DEAD_LETTER_QUEUE = "dead_letter"

EXPIRE_RESERVATION = "expire_reservation"
# One entry per row of the Tasks table in 05-async.md that is implemented or already dispatched.
TASK_ROUTES = {
    "noop": {"queue": DEFAULT_QUEUE},
    EXPIRE_RESERVATION: {"queue": DEFAULT_QUEUE},
}

# Not `correlation_id`: Celery hides a header with that name behind its own task id, and a retry
# drops it (14-logging.md, "Correlation").
CORRELATION_HEADER = "ticketlab_correlation_id"

# kombu's pool limit is global to the process, and a worker child holds both apps, so both set the
# same value: shrinking a pool in use raises. The first change, from kombu's own 10, happens when
# the dispatcher is built.
BROKER_POOL_LIMIT = 4
# connect, socket read, socket write and publisher confirm, each. Without the socket timeouts a
# publish hangs for as long as RabbitMQ keeps a memory or disk alarm.
PRODUCER_TIMEOUT_S = 1.0


def task_queues() -> tuple[Queue, ...]:
    """The work queues; a message rejected without requeue goes to the dead-letter exchange."""
    return tuple(
        Queue(
            name,
            exchange=Exchange(name, type="direct", durable=True),
            routing_key=name,
            durable=True,
            queue_arguments={"x-dead-letter-exchange": DEAD_LETTER_EXCHANGE},
        )
        for name in QUEUE_NAMES
    )


def dead_letter_queue() -> Queue:
    exchange = Exchange(DEAD_LETTER_EXCHANGE, type="fanout", durable=True)
    return Queue(DEAD_LETTER_QUEUE, exchange=exchange, durable=True)


def _common_config(settings: Settings) -> dict[str, Any]:
    return {
        "broker_url": broker_url(settings),
        "broker_pool_limit": BROKER_POOL_LIMIT,
        "broker_transport_options": {"confirm_publish": True},
        "task_serializer": "json",
        "accept_content": ["json"],
        "timezone": "UTC",
        "enable_utc": True,
        "task_queues": task_queues(),
        "task_default_queue": DEFAULT_QUEUE,
        "task_routes": TASK_ROUTES,
        # A misspelt queue name is an error, never a new queue without a dead-letter exchange.
        "task_create_missing_queues": False,
        "task_ignore_result": True,
    }


def worker_config(settings: Settings) -> dict[str, Any]:
    return {
        **_common_config(settings),
        "result_backend": result_backend_url(settings),
        "result_serializer": "json",
        "task_acks_late": True,
        "task_reject_on_worker_lost": True,
        "task_acks_on_failure_or_timeout": False,
        "worker_prefetch_multiplier": 1,
        "worker_hijack_root_logger": False,
        "broker_connection_retry_on_startup": True,
        # RabbitMQ 4 denies transient non-exclusive queues (deprecated feature
        # transient_nonexcl_queues); Celery's remote-control and event queues are transient, so
        # they are declared exclusive to their connection (05-async.md).
        "control_queue_exclusive": True,
        "event_queue_exclusive": True,
    }


def producer_config(settings: Settings) -> dict[str, Any]:
    """No result backend: with one, sending also contacts Redis and waits for it when it is down."""
    return {
        **_common_config(settings),
        "broker_connection_timeout": PRODUCER_TIMEOUT_S,
        # Never on the worker: a read timeout would also cut its idle consumer connection.
        "broker_transport_options": {
            "confirm_publish": True,
            "read_timeout": PRODUCER_TIMEOUT_S,
            "write_timeout": PRODUCER_TIMEOUT_S,
        },
        # One immediate retry: after a broker restart the pooled connection is dead, and only
        # publishing on it reveals that.
        "task_publish_retry": True,
        "task_publish_retry_policy": {
            "max_retries": 1,
            "interval_start": 0,
            "interval_step": 0,
            "interval_max": 0,
        },
    }


def create_producer_app(settings: Settings) -> Celery:
    """A Celery app that only publishes; it never becomes the process's current app."""
    app = Celery("ticketlab-producer", set_as_current=False)
    app.conf.update(producer_config(settings))
    return app
