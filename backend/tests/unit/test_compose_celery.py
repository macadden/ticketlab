"""The Celery services of the local stack (docs/spec/05-async.md, "Queues and workers")."""

from app.infrastructure.celery_config import BEAT_SCHEDULE, TASK_ROUTES
from tests.compose import compose_services, worker_queues


def test_every_routed_queue_has_a_worker() -> None:
    # Without a consumer the messages just wait: no error, no log line, and Beat stays healthy. A
    # day that adds a route adds its worker in the same change.
    routed = {route["queue"] for route in TASK_ROUTES.values()}
    scheduled = {
        entry["options"].get("queue", TASK_ROUTES[entry["task"]]["queue"])
        for entry in BEAT_SCHEDULE.values()
    }
    consumed = {queue for queues in worker_queues().values() for queue in queues}
    assert routed | scheduled <= consumed


def test_there_is_exactly_one_beat() -> None:
    services = compose_services()
    beats = [name for name, service in services.items() if "beat" in service.get("command", [])]
    assert beats == ["beat"]
    beat = services["beat"]
    # Compose refuses to scale a service with a fixed name.
    assert beat["container_name"] == "ticketlab-beat"
    assert "ports" not in beat
    assert set(beat["depends_on"]) == {"rabbitmq"}
    # No worker runs an embedded scheduler either.
    for service in services.values():
        assert not {"-B", "--beat"} & set(service.get("command", []))
