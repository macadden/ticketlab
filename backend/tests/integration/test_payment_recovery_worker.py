"""A stored decision survives a refused publish and a PostgreSQL outage, with real workers (R-01).

worker-default runs the sweep, as Beat sends it, and worker-payments applies the payment. The three
servers belong to this file, because the tests stop them.
"""

import asyncio
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import timedelta

import pytest
import structlog
from testcontainers.core.container import DockerContainer

from app.domain.ids import new_id
from app.infrastructure.celery_config import (
    BEAT_SCHEDULE,
    SWEEP_UNAPPLIED_PAYMENTS,
    create_producer_app,
)
from app.infrastructure.settings import Settings
from app.ports.errors import DependencyUnavailable
from tests.containers import (
    PostgresServer,
    RabbitServer,
    postgres_server,
    rabbitmq_server,
    redis_server,
)
from tests.integration.box_office import BoxOffice, eventually, now, open_box_office
from tests.integration.workers import broker_env, log_lines, running_worker

pytestmark = [pytest.mark.runtime, pytest.mark.logging]


@pytest.fixture
def postgres() -> Iterator[PostgresServer]:
    with postgres_server() as server:
        yield server


@pytest.fixture
def broker() -> Iterator[RabbitServer]:
    with rabbitmq_server() as server:
        yield server


@pytest.fixture
def settings(postgres: PostgresServer, broker: RabbitServer) -> Iterator[Settings]:
    with redis_server() as redis:
        rabbit = ("rabbitmq_host", "rabbitmq_port", "rabbitmq_password")
        cache = ("redis_host", "redis_port", "redis_password")
        changes = {name: getattr(broker.settings, name) for name in rabbit}
        changes |= {name: getattr(redis.settings, name) for name in cache}
        yield postgres.settings.model_copy(update=changes)


@pytest.fixture
def workers(
    settings: Settings, broker: RabbitServer, backend_image: str
) -> Iterator[dict[str, DockerContainer]]:
    env = {
        "TICKETLAB_RUNTIME": "local",
        **broker_env(broker),
        "TICKETLAB_DB_HOST": "host.docker.internal",
        "TICKETLAB_DB_PORT": str(settings.db_port),
        "TICKETLAB_DB_APP_PASSWORD": settings.db_app_password.get_secret_value(),
        "TICKETLAB_REDIS_HOST": "host.docker.internal",
        "TICKETLAB_REDIS_PORT": str(settings.redis_port),
        "TICKETLAB_REDIS_PASSWORD": settings.redis_password.get_secret_value(),
        "TICKETLAB_IDENTITY_PEPPER": settings.identity_pepper.get_secret_value(),
    }
    with (
        running_worker(backend_image, env, service="worker-default") as default,
        running_worker(backend_image, env, service="worker-payments") as payments,
    ):
        yield {"default": default, "payments": payments}


@pytest.fixture
async def office(settings: Settings) -> AsyncIterator[BoxOffice]:
    async with open_box_office(settings) as opened:
        opened.clock = lambda: now() - timedelta(minutes=2)  # so its recovery is already due
        yield opened


async def _checkout(office: BoxOffice) -> tuple[uuid.UUID, uuid.UUID]:
    """A payment and its reservation, still without a decision. Its expiry timer is not sent."""
    event_id, [ticket] = await office.event(10)
    buyer = await office.buyer()
    held = (await office.reserve(buyer, event_id, {ticket: 2})).reservation
    return (await office.checkout(buyer, held.id)).payment_id, held.id


async def _logged(worker: DockerContainer, **matching: object) -> None:
    async def logged() -> bool:
        return bool(log_lines(worker, **matching))

    await eventually(logged, timeout_s=60, every_s=0.2)


async def _sweep(settings: Settings) -> None:
    """The message Beat sends every minute."""
    producer = create_producer_app(settings)
    entry = BEAT_SCHEDULE[SWEEP_UNAPPLIED_PAYMENTS]
    await asyncio.to_thread(producer.send_task, entry["task"], **entry["options"])
    producer.close()


def _depths(broker: RabbitServer) -> dict[str, int]:
    lines = broker.ctl("list_queues", "--vhost", "ticketlab", "name", "messages").splitlines()
    return {name: int(depth) for name, depth in (line.split() for line in lines[1:])}


async def _applied_once(
    office: BoxOffice,
    workers: dict[str, DockerContainer],
    payment_id: uuid.UUID,
    reservation_id: uuid.UUID,
) -> None:
    await _logged(workers["payments"], event="payment.approved", resource_id=str(payment_id))
    await _logged(workers["payments"], event="task.succeeded", task_name="process_payment")
    [swept] = log_lines(workers["default"], event="payment.sweep_enqueued")
    assert swept["count"] == 1
    books = await office.books(reservation_id)
    assert (books.payments, books.reservation) == ((("APPROVED", None),), "CONFIRMED")
    assert (books.units, books.tickets) == (((0, 2),), 2)
    assert books.outbox == ("ReservationConfirmed",)
    # The message is a new one: it carries the correlation id of the sweep that sent it.
    [event] = await office.expired_events(reservation_id)
    assert str(event.correlation_id) == swept["correlation_id"]
    assert await office.process(payment_id) is False
    assert await office.books(reservation_id) == books


async def test_a_publish_refused_after_the_store_is_recovered(
    office: BoxOffice,
    workers: dict[str, DockerContainer],
    broker: RabbitServer,
    settings: Settings,
) -> None:
    payment_id, reservation_id = await _checkout(office)
    office.tasks = office.infrastructure.resources.tasks  # the real dispatcher
    await asyncio.to_thread(broker.ctl, "stop_app")
    await office.decide(await office.approval(payment_id))  # and the webhook answers 202
    [refused] = office.failures.errors
    assert isinstance(refused, DependencyUnavailable)
    await asyncio.to_thread(broker.ctl, "start_app")
    await asyncio.to_thread(broker.wait_ready)
    assert (await office.books(reservation_id)).payments == (("PENDING", None),)
    assert log_lines(workers["payments"], task_name="process_payment") == []

    await _sweep(settings)
    await _applied_once(office, workers, payment_id, reservation_id)
    assert _depths(broker)["dead_letter"] == 0


async def test_a_payment_that_ran_out_of_retries_is_recovered(
    office: BoxOffice,
    workers: dict[str, DockerContainer],
    broker: RabbitServer,
    settings: Settings,
    postgres: PostgresServer,
) -> None:
    payment_id, reservation_id = await _checkout(office)
    await office.decide(await office.approval(payment_id))
    correlation_id = str(new_id())
    await postgres.stop()
    with structlog.contextvars.bound_contextvars(correlation_id=correlation_id):
        await office.infrastructure.resources.tasks.process_payment(payment_id)
    about = {"correlation_id": correlation_id, "task_name": "process_payment"}
    await _logged(workers["payments"], event="task.failed", **about)
    retries = log_lines(workers["payments"], event="task.retry_scheduled", **about)
    assert [line["attempt"] for line in retries] == [1, 2, 3]
    [failed] = log_lines(workers["payments"], event="task.failed", **about)
    assert (failed["attempt"], failed["exc_type"]) == (4, "DependencyUnavailable")
    assert _depths(broker)["dead_letter"] == 1

    await postgres.start()
    assert (await office.books(reservation_id)).payments == (("PENDING", None),)
    await _sweep(settings)
    await _applied_once(office, workers, payment_id, reservation_id)
    # The first message is still there for whoever looks into the failure.
    assert (_depths(broker)["dead_letter"], _depths(broker)["payments"]) == (1, 0)
