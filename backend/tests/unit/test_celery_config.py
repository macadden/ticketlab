"""The Celery global configuration is exactly the one in docs/spec/05-async.md."""

from app.worker.celery_app import celery_config
from tests.factories import make_settings

EXPECTED = {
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
    "task_default_queue": "default",
    "broker_connection_retry_on_startup": True,
    "control_queue_exclusive": True,
    "event_queue_exclusive": True,
}


def test_global_config_matches_the_spec() -> None:
    config = celery_config(make_settings("local"))
    assert {
        k: v for k, v in config.items() if k not in {"broker_url", "result_backend"}
    } == EXPECTED


def test_broker_is_the_ticketlab_user_and_vhost_and_results_use_redis_db_1() -> None:
    config = celery_config(make_settings("local", rabbitmq_host="rabbitmq", redis_host="redis"))
    assert config["broker_url"].startswith("amqp://ticketlab:")
    assert config["broker_url"].endswith("@rabbitmq:1/ticketlab")
    assert config["result_backend"].endswith("@redis:1/1")
