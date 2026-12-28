"""The reservation timers wait in RabbitMQ, not in the worker (ADR 0016).

Its own broker: the tests restart it and shorten TTLs with a policy (RabbitMQ applies the lower of
policy and queue argument), so no production setting exists for that.
"""

import time
from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from typing import Any

import pytest
import structlog

from app.adapters.celery_task_dispatcher import CeleryTaskDispatcher
from app.domain.ids import new_id
from app.domain.reservations import HOLD_DURATION
from app.infrastructure.celery_config import create_producer_app, wait_queues
from tests.containers import RabbitServer, rabbitmq_server, wait_until
from tests.integration.workers import log_lines, running_worker, throwaway_env

SHORT = timedelta(seconds=20)


@pytest.fixture
def broker() -> Iterator[RabbitServer]:
    with rabbitmq_server() as server:
        yield server


@pytest.fixture
async def dispatcher(broker: RabbitServer) -> AsyncIterator[CeleryTaskDispatcher]:
    created = CeleryTaskDispatcher(create_producer_app(broker.settings))
    yield created
    await created.aclose()


def _shorten(broker: RabbitServer, queue: str) -> None:
    pattern, policy = f"^{queue}$", '{"message-ttl":500}'
    broker.ctl(
        "set_policy", "--vhost", "ticketlab", "--apply-to", "queues", "short", pattern, policy
    )


def _next_message(broker: RabbitServer, timeout_s: float) -> Any:
    found: list[Any] = []
    with broker.connection() as connection:
        channel = connection.channel()

        def arrived() -> bool:
            message = channel.basic_get("default", no_ack=True)
            if message is not None:
                found.append(message)
            return bool(found)

        wait_until(arrived, "a message in default", timeout_s)
    return found[0]


def _waiting(broker: RabbitServer, queue: str) -> int:
    listed = broker.ctl("list_queues", "--vhost", "ticketlab", "name", "messages")
    return int(dict(line.split() for line in listed.splitlines()[1:])[queue])


async def test_waiting_timers_do_not_stop_the_worker(
    broker: RabbitServer, dispatcher: CeleryTaskDispatcher, backend_image: str
) -> None:
    for _ in range(50):
        await dispatcher.expire_reservation(new_id(), delay=HOLD_DURATION)
    _shorten(broker, "expiry_tick")
    producer = create_producer_app(broker.settings)
    with running_worker(backend_image, throwaway_env(broker), probe_tasks=True) as worker:
        # The second one arrives by dead-lettering, and its retry must still go to `default`.
        for queue in ("default", wait_queues()[1]):
            sent = producer.send_task("probe_fails_once", queue=queue, ignore_result=True)
            wait_until(
                lambda id_=sent.id: bool(log_lines(worker, task_id=id_, event="task.succeeded")),
                "an immediate task",
                timeout_s=15,
            )
    producer.close()
    assert _waiting(broker, "expiry_wait") == 50


@pytest.mark.parametrize(
    ("queue", "delay"), [("expiry_wait", HOLD_DURATION), ("expiry_tick", SHORT)]
)
async def test_a_timer_reaches_default_with_its_correlation_id(
    broker: RabbitServer, dispatcher: CeleryTaskDispatcher, queue: str, delay: timedelta
) -> None:
    # `default` is declared by the publish itself: no worker has ever run on this broker.
    _shorten(broker, queue)
    reservation_id, correlation_id = new_id(), str(new_id())
    with structlog.contextvars.bound_contextvars(correlation_id=correlation_id):
        await dispatcher.expire_reservation(reservation_id, delay=delay)
    message = _next_message(broker, timeout_s=10)
    assert message.headers["x-death"][0]["queue"] == queue
    assert message.headers["ticketlab_correlation_id"] == correlation_id
    assert message.headers["eta"] is None
    assert str(reservation_id) in message.body


async def test_timers_survive_a_broker_restart(
    broker: RabbitServer, dispatcher: CeleryTaskDispatcher
) -> None:
    await dispatcher.expire_reservation(new_id(), delay=HOLD_DURATION)
    reservation_id = new_id()
    started = time.monotonic()
    await dispatcher.expire_reservation(reservation_id, delay=SHORT)
    broker.container.get_wrapped_container().restart()
    broker.wait_ready()
    message = _next_message(broker, timeout_s=45)
    assert str(reservation_id) in message.body
    # Its real TTL, counted from the publish and not from the restart.
    assert 29 < time.monotonic() - started < 40
    assert _waiting(broker, "expiry_wait") == 1
