"""Queues, routing and configuration shared by the Celery worker and the producer.

docs/spec/05-async.md is the reference; ADR 0015, 0016 and 0018 the decisions. Both sides declare a
queue with the same arguments because both read them here: RabbitMQ refuses to redeclare it
otherwise (406 PRECONDITION_FAILED).
"""

from datetime import timedelta
from typing import Any

from celery import Celery
from kombu import Exchange, Queue

from app.domain.reservations import HOLD_DURATION
from app.infrastructure.broker import broker_url, result_backend_url
from app.infrastructure.settings import Settings

DEFAULT_QUEUE = "default"
PAYMENTS_QUEUE = "payments"
QUEUE_NAMES = (DEFAULT_QUEUE, PAYMENTS_QUEUE, "tickets")
# Messages from Beat that the next run replaces. They expire, and here an expired or failed one is
# dropped: on `default` it would pile up in dead_letter among the real failures (ADR 0018).
PERIODIC_QUEUE = "periodic"
DEAD_LETTER_EXCHANGE = "dlx"
DEAD_LETTER_QUEUE = "dead_letter"

EXPIRE_RESERVATION = "expire_reservation"
SWEEP_EXPIRED_RESERVATIONS = "sweep_expired_reservations"
RECONCILE_STOCK = "reconcile_stock"
PROCESS_PAYMENT = "process_payment"
SWEEP_UNAPPLIED_PAYMENTS = "sweep_unapplied_payments"
# One entry per row of the Tasks table in 05-async.md that is implemented or already dispatched.
TASK_ROUTES = {
    "noop": {"queue": DEFAULT_QUEUE},
    EXPIRE_RESERVATION: {"queue": DEFAULT_QUEUE},
    SWEEP_EXPIRED_RESERVATIONS: {"queue": PERIODIC_QUEUE},
    RECONCILE_STOCK: {"queue": PERIODIC_QUEUE},
    PROCESS_PAYMENT: {"queue": PAYMENTS_QUEUE},
    SWEEP_UNAPPLIED_PAYMENTS: {"queue": PERIODIC_QUEUE},
}


def _every(period: timedelta, task: str) -> dict[str, Any]:
    # `expires` is the period: a run that waited that long is about to be replaced.
    return {"task": task, "schedule": period, "options": {"expires": period.total_seconds()}}


BEAT_SCHEDULE = {
    SWEEP_EXPIRED_RESERVATIONS: _every(timedelta(seconds=60), SWEEP_EXPIRED_RESERVATIONS),
    RECONCILE_STOCK: _every(timedelta(minutes=5), RECONCILE_STOCK),
    SWEEP_UNAPPLIED_PAYMENTS: _every(timedelta(seconds=60), SWEEP_UNAPPLIED_PAYMENTS),
}

# The longest countdown, ETA or retry wait on a work queue. The worker keeps such a message
# unacknowledged until it is due, and RabbitMQ 4 no longer lets Celery raise the prefetch for it, so
# each one takes a process out of service. Longer waits use a wait queue (ADR 0016).
MAX_COUNTDOWN_S = 16
# `default_retry_delay` of every task: the wait before Celery sends again a task whose process died.
# It ignores the task's backoff, and Celery's own default is 180 s (ADR 0020).
LOST_PROCESS_DELAY_S = 4

# No worker consumes these: a message waits its queue's TTL and then goes to `default`. One TTL per
# queue, because RabbitMQ only expires messages at the head.
EXPIRY_WAIT_QUEUE = "expiry_wait"
EXPIRY_TICK_QUEUE = "expiry_tick"
EXPIRY_TICK = timedelta(seconds=30)
# One second more than a full hold, so its message does not arrive early.
EXPIRY_WAIT = HOLD_DURATION + timedelta(seconds=1)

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
    """The work queues. A message rejected without requeue goes to the dead-letter exchange, except
    on `periodic`, which has none."""
    work = tuple(
        Queue(
            name,
            exchange=Exchange(name, type="direct", durable=True),
            routing_key=name,
            durable=True,
            queue_arguments={"x-dead-letter-exchange": DEAD_LETTER_EXCHANGE},
        )
        for name in QUEUE_NAMES
    )
    exchange = Exchange(PERIODIC_QUEUE, type="direct", durable=True)
    return *work, Queue(PERIODIC_QUEUE, exchange=exchange, routing_key=PERIODIC_QUEUE, durable=True)


def dead_letter_queue() -> Queue:
    exchange = Exchange(DEAD_LETTER_EXCHANGE, type="fanout", durable=True)
    return Queue(DEAD_LETTER_QUEUE, exchange=exchange, durable=True)


def _wait_queue(name: str, ttl: timedelta) -> Queue:
    return Queue(
        name,
        durable=True,
        queue_arguments={
            "x-message-ttl": int(ttl.total_seconds() * 1000),
            # The default exchange routes by queue name. Without the key the message would return
            # to its own queue, and RabbitMQ drops it as a cycle.
            "x-dead-letter-exchange": "",
            "x-dead-letter-routing-key": DEFAULT_QUEUE,
        },
    )


def wait_queues() -> tuple[Queue, Queue]:
    """expiry_wait and expiry_tick. Never in `task_queues`: a worker without -Q consumes those."""
    return (
        _wait_queue(EXPIRY_WAIT_QUEUE, EXPIRY_WAIT),
        _wait_queue(EXPIRY_TICK_QUEUE, EXPIRY_TICK),
    )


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
        # Counts a lost process against max_retries. Without it the message is requeued without
        # limit (ADR 0020).
        "task_retry_on_worker_lost": True,
        "task_acks_on_failure_or_timeout": False,
        "worker_prefetch_multiplier": 1,
        "worker_hijack_root_logger": False,
        "broker_connection_retry_on_startup": True,
        # Never give up: after Celery's 100 attempts a worker exits, and Beat's health check stops
        # answering for good while its scheduler goes on.
        "broker_connection_max_retries": None,
        "beat_schedule": BEAT_SCHEDULE,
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
