"""CeleryTaskDispatcher against a broker that restarts, blocks or loses its queue (ADR 0015).

Its own RabbitMQ container: these tests break it on purpose.
"""

import asyncio
import threading
import time
from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from typing import Any

import pytest
import structlog
from celery import current_app
from kombu import pools

from app.adapters.celery_task_dispatcher import (
    CLOSE_TIMEOUT_S,
    PUBLISH_TIMEOUT_S,
    CeleryTaskDispatcher,
)
from app.domain.ids import new_id
from app.infrastructure.celery_config import create_producer_app
from app.infrastructure.container import build_infrastructure
from app.ports.errors import DependencyUnavailable
from tests.containers import RabbitServer, rabbitmq_server, wait_until

NOW = timedelta(0)


@pytest.fixture(scope="module")
def broker() -> Iterator[RabbitServer]:
    with rabbitmq_server() as server:
        yield server


@pytest.fixture
async def dispatcher(broker: RabbitServer) -> AsyncIterator[CeleryTaskDispatcher]:
    _purge(broker)
    created = CeleryTaskDispatcher(create_producer_app(broker.settings))
    yield created
    await created.aclose()


def _purge(broker: RabbitServer) -> None:
    if "default" in broker.ctl("list_queues", "--vhost", "ticketlab", "name").split():
        broker.ctl("purge_queue", "--vhost", "ticketlab", "default")


def _messages(broker: RabbitServer) -> list[Any]:
    found = []
    with broker.connection() as connection:
        channel = connection.channel()
        while (message := channel.basic_get("default", no_ack=True)) is not None:
            found.append(message)
    return found


async def _send(dispatcher: CeleryTaskDispatcher) -> None:
    await dispatcher.expire_reservation(new_id(), delay=NOW)


@pytest.mark.parametrize("bound", ["correlation_id", "request_id"])
async def test_the_header_carries_the_bound_id(
    broker: RabbitServer, dispatcher: CeleryTaskDispatcher, bound: str
) -> None:
    expected = str(new_id())
    ids = {"request_id": str(new_id()), bound: expected}
    with structlog.contextvars.bound_contextvars(**ids):
        await _send(dispatcher)
    [message] = _messages(broker)
    assert message.headers["ticketlab_correlation_id"] == expected


async def test_a_queue_deleted_under_a_live_connection_is_reported(
    broker: RabbitServer, dispatcher: CeleryTaskDispatcher
) -> None:
    await _send(dispatcher)
    broker.ctl("delete_queue", "--vhost", "ticketlab", "default")
    # Confirmed by RabbitMQ and dropped, if it were not published as mandatory.
    with pytest.raises(DependencyUnavailable):
        await _send(dispatcher)
    await _send(dispatcher)  # the new connection declares the queue again
    assert len(_messages(broker)) == 1


async def test_the_first_publish_after_a_broker_restart_succeeds(
    broker: RabbitServer, dispatcher: CeleryTaskDispatcher
) -> None:
    await _send(dispatcher)
    broker.container.get_wrapped_container().restart()
    broker.wait_ready()
    await _send(dispatcher)
    assert len(_messages(broker)) == 2  # durable queue, persistent messages


async def test_a_memory_alarm_is_reported_in_bounded_time(broker: RabbitServer) -> None:
    app = create_producer_app(broker.settings)
    dispatcher = CeleryTaskDispatcher(app)
    await _send(dispatcher)
    broker.ctl("set_vm_memory_high_watermark", "0.00001")
    try:
        await asyncio.sleep(3)
        started = time.monotonic()
        # More publishes than threads: the last ones wait for a thread and are cut by the limit.
        results = await asyncio.gather(
            *(_send(dispatcher) for _ in range(6)), return_exceptions=True
        )
        elapsed = time.monotonic() - started
        assert [type(result) for result in results] == [DependencyUnavailable] * 6
        assert elapsed < PUBLISH_TIMEOUT_S + 1
        # The default executor, shared with the readiness check, was never used.
        assert await asyncio.wait_for(asyncio.to_thread(lambda: True), 1)
        # Closing with every thread stuck is bounded too, and still empties kombu's registry.
        stuck = [asyncio.create_task(_send(dispatcher)) for _ in range(4)]
        await asyncio.sleep(0.2)
        pool = pools.connections[app.connection_for_write()]
        started = time.monotonic()
        await dispatcher.aclose()
        assert time.monotonic() - started < CLOSE_TIMEOUT_S + 1
        assert pools.connections[app.connection_for_write()] is not pool
        await asyncio.gather(*stuck, return_exceptions=True)
    finally:
        broker.ctl("set_vm_memory_high_watermark", "0.6")
    wait_until(
        lambda: not [t for t in threading.enumerate() if t.name.startswith("publish")],
        "publish threads end by themselves",
        timeout_s=15,
    )


async def test_a_new_infrastructure_can_publish_after_the_first_one_closed(
    broker: RabbitServer,
) -> None:
    # kombu's registry would hand the closed pool to the second one ("Acquire on closed pool").
    _purge(broker)
    before = current_app._get_current_object()  # type: ignore[attr-defined]
    for _ in range(2):
        infrastructure = build_infrastructure(broker.settings)
        await infrastructure.start()
        try:
            await _send(infrastructure.resources.tasks)
        finally:
            await infrastructure.aclose()
    assert len(_messages(broker)) == 2
    assert current_app._get_current_object() is before  # type: ignore[attr-defined]
    assert _open_connections(broker) == 0


def _open_connections(broker: RabbitServer) -> int:
    def none_left() -> bool:
        return broker.ctl("list_connections", "pid").split() in ([], ["pid"])

    wait_until(none_left, "producer connections closed", timeout_s=15)
    return 0
