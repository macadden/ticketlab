"""Queues and configuration of the worker and the producer are those of docs/spec/05-async.md."""

from datetime import timedelta
from typing import Any

from celery import Celery, current_app
from kombu import pools

from app.adapters.celery_task_dispatcher import CeleryTaskDispatcher
from app.infrastructure.celery_config import (
    BROKER_POOL_LIMIT,
    create_producer_app,
    dead_letter_queue,
    producer_config,
    task_queues,
    wait_queues,
    worker_config,
)
from tests.factories import make_settings

COMMON = {
    "broker_pool_limit": 4,
    "task_serializer": "json",
    "accept_content": ["json"],
    "timezone": "UTC",
    "enable_utc": True,
    "task_default_queue": "default",
    "task_routes": {
        "noop": {"queue": "default"},
        "expire_reservation": {"queue": "default"},
        "sweep_expired_reservations": {"queue": "periodic"},
        "reconcile_stock": {"queue": "periodic"},
        "process_payment": {"queue": "payments"},
        "sweep_unapplied_payments": {"queue": "periodic"},
    },
    "task_create_missing_queues": False,
    "task_ignore_result": True,
}
WORKER = {
    **COMMON,
    "broker_transport_options": {"confirm_publish": True},
    "result_serializer": "json",
    "task_acks_late": True,
    "task_reject_on_worker_lost": True,
    "task_retry_on_worker_lost": True,
    "task_acks_on_failure_or_timeout": False,
    "worker_prefetch_multiplier": 1,
    "worker_hijack_root_logger": False,
    "broker_connection_retry_on_startup": True,
    "broker_connection_max_retries": None,
    "beat_schedule": {
        "sweep_expired_reservations": {
            "task": "sweep_expired_reservations",
            "schedule": timedelta(seconds=60),
            "options": {"expires": 60},
        },
        "reconcile_stock": {
            "task": "reconcile_stock",
            "schedule": timedelta(seconds=300),
            "options": {"expires": 300},
        },
        "sweep_unapplied_payments": {
            "task": "sweep_unapplied_payments",
            "schedule": timedelta(seconds=60),
            "options": {"expires": 60},
        },
    },
    "control_queue_exclusive": True,
    "event_queue_exclusive": True,
}
PRODUCER = {
    **COMMON,
    "broker_connection_timeout": 1.0,
    "broker_transport_options": {
        "confirm_publish": True,
        "read_timeout": 1.0,
        "write_timeout": 1.0,
    },
    "task_publish_retry": True,
    "task_publish_retry_policy": {
        "max_retries": 1,
        "interval_start": 0,
        "interval_step": 0,
        "interval_max": 0,
    },
}


def _plain(config: dict[str, Any]) -> dict[str, Any]:
    elsewhere = {"broker_url", "result_backend", "task_queues"}
    return {key: value for key, value in config.items() if key not in elsewhere}


def test_the_worker_config_matches_the_spec() -> None:
    assert _plain(worker_config(make_settings("local"))) == WORKER


def test_the_producer_config_matches_the_spec() -> None:
    config = producer_config(make_settings("local"))
    assert _plain(config) == PRODUCER
    # With a result backend, sending a task also contacts Redis.
    assert "result_backend" not in config


def test_broker_is_the_ticketlab_user_and_vhost_and_results_use_redis_db_1() -> None:
    config = worker_config(make_settings("local", rabbitmq_host="rabbitmq", redis_host="redis"))
    assert config["broker_url"].startswith("amqp://ticketlab:")
    assert config["broker_url"].endswith("@rabbitmq:1/ticketlab")
    assert config["result_backend"].endswith("@redis:1/1")


def test_every_work_queue_but_periodic_dead_letters_to_dlx() -> None:
    *queues, periodic = task_queues()
    # With a dead-letter exchange, every expired Beat message would reach dead_letter (ADR 0018).
    assert (periodic.name, periodic.durable) == ("periodic", True)
    assert not periodic.queue_arguments
    assert [queue.name for queue in queues] == ["default", "payments", "tickets"]
    for queue in queues:
        assert queue.durable
        assert queue.queue_arguments == {"x-dead-letter-exchange": "dlx"}


def test_the_wait_queues_return_to_default_after_one_ttl() -> None:
    # Exact values: tests shorten the TTL with a broker policy, which would hide a wrong one.
    to_default = {"x-dead-letter-exchange": "", "x-dead-letter-routing-key": "default"}
    assert [(queue.name, queue.durable, queue.queue_arguments) for queue in wait_queues()] == [
        ("expiry_wait", True, {"x-message-ttl": 601_000, **to_default}),
        ("expiry_tick", True, {"x-message-ttl": 30_000, **to_default}),
    ]


def test_the_dead_letter_queue_takes_everything_from_dlx() -> None:
    queue = dead_letter_queue()
    assert (queue.name, queue.durable) == ("dead_letter", True)
    exchange = queue.exchange
    assert (exchange.name, exchange.type, exchange.durable) == ("dlx", "fanout", True)
    assert not queue.queue_arguments  # it dead-letters nowhere


def test_the_producer_never_becomes_the_current_app() -> None:
    before = current_app._get_current_object()  # type: ignore[attr-defined]
    producer = create_producer_app(make_settings("local"))
    assert current_app._get_current_object() is before  # type: ignore[attr-defined]
    producer.close()


async def test_the_dispatcher_builds_its_pool_before_any_publish() -> None:
    # Built by the first publishes, two threads would race on kombu's process-wide pool limit.
    pools.set_limit(10, force=True)  # a fresh process
    app = create_producer_app(make_settings("local"))
    key = app.connection_for_write()
    registered = len(pools.producers)
    dispatcher = CeleryTaskDispatcher(app)
    assert len(pools.producers) == registered + 1
    assert pools.producers[key] is app.producer_pool
    assert pools.get_limit() == BROKER_POOL_LIMIT
    await dispatcher.aclose()
    assert len(pools.producers) == registered


def test_the_worker_app_never_shares_a_pool_with_the_dispatcher() -> None:
    # A worker child holds both: closing the dispatcher must not close the worker's pool.
    worker = Celery("worker", set_as_current=False)
    worker.conf.update(worker_config(make_settings("local")))
    producer = create_producer_app(make_settings("local"))
    assert hash(worker.connection_for_write()) != hash(producer.connection_for_write())
    producer.close()
    worker.close()
