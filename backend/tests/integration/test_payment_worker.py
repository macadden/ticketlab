"""process_payment in the real worker-payments, from its message to the sold units (R-01)."""

import asyncio
from collections.abc import AsyncIterator, Iterator

import pytest
import structlog
from sqlalchemy import update
from testcontainers.core.container import DockerContainer

from app.domain.ids import new_id
from app.domain.reservations import Reservation
from app.infrastructure.db.models import TicketTypeRow
from tests.containers import RabbitServer, RedisServer, rabbitmq_server, redis_server
from tests.integration.box_office import BoxOffice, eventually, open_box_office
from tests.integration.conftest import Stack
from tests.integration.workers import broker_env, log_lines, running_worker


@pytest.fixture(scope="module")
def broker() -> Iterator[RabbitServer]:
    """Its own broker: one test leaves a message in dead_letter."""
    with rabbitmq_server() as server:
        yield server


@pytest.fixture
def redis() -> Iterator[RedisServer]:
    """Only the worker uses it, so stopping it leaves the shared stack alone."""
    with redis_server() as server:
        yield server


@pytest.fixture
def worker(
    migrated_stack: Stack, broker: RabbitServer, redis: RedisServer, backend_image: str
) -> Iterator[DockerContainer]:
    env = migrated_stack.container_env() | broker_env(broker)
    env["TICKETLAB_REDIS_HOST"] = "host.docker.internal"
    env["TICKETLAB_REDIS_PORT"] = str(redis.settings.redis_port)
    env["TICKETLAB_REDIS_PASSWORD"] = redis.settings.redis_password.get_secret_value()
    network, service = migrated_stack.network, "worker-payments"
    with running_worker(backend_image, env, network=network, service=service) as container:
        yield container


@pytest.fixture
async def office(migrated_stack: Stack, broker: RabbitServer) -> AsyncIterator[BoxOffice]:
    rabbit = ("rabbitmq_host", "rabbitmq_port", "rabbitmq_password")
    changes = {name: getattr(broker.settings, name) for name in rabbit}
    async with open_box_office(migrated_stack.settings.model_copy(update=changes)) as opened:
        opened.tasks = opened.infrastructure.resources.tasks  # the real dispatcher
        yield opened


async def _pay(office: BoxOffice, correlation_id: str, *, drift: bool = False) -> Reservation:
    """Its decision is stored and the message sent, as the webhook will do."""
    event_id, [ticket] = await office.event(10)
    buyer = await office.buyer()
    office.tasks, tasks = _Silent(), office.tasks
    held = (await office.reserve(buyer, event_id, {ticket: 2})).reservation
    office.tasks = tasks
    paid = await office.checkout(buyer, held.id)
    if drift:
        async with office.engine.begin() as db:
            lost = update(TicketTypeRow).where(TicketTypeRow.id == ticket)
            await db.execute(lost.values(held=1))
    with structlog.contextvars.bound_contextvars(correlation_id=correlation_id):
        await office.decide(await office.approval(paid.payment_id))
    return held


class _Silent:
    """The expiry timer of the hold is not part of these tests."""

    async def expire_reservation(self, *_: object, **__: object) -> None: ...


async def _finished(worker: DockerContainer, event: str, correlation_id: str) -> None:
    async def logged() -> bool:
        # A worker that died fails here with its last error, not after a timeout.
        assert _running(worker), log_lines(worker, level="critical")
        return bool(log_lines(worker, event=event, correlation_id=correlation_id))

    await eventually(logged, timeout_s=40, every_s=0.2)


def _running(worker: DockerContainer) -> bool:
    container = worker.get_wrapped_container()
    container.reload()
    return bool(container.status == "running")


@pytest.mark.runtime
@pytest.mark.logging
async def test_payments_are_confirmed_while_redis_is_down(
    office: BoxOffice, worker: DockerContainer, redis: RedisServer, broker: RabbitServer
) -> None:
    await asyncio.to_thread(redis.container.get_wrapped_container().stop)
    ids = [str(new_id()) for _ in range(3)]
    first = await _pay(office, ids[0])
    await _finished(worker, "task.succeeded", ids[0])
    # A task that fails for good is where Celery could try to write a result to Redis.
    broken = await _pay(office, ids[1], drift=True)
    await _finished(worker, "task.failed", ids[1])
    last = await _pay(office, ids[2])
    await _finished(worker, "task.succeeded", ids[2])

    for held, correlation_id in ((first, ids[0]), (last, ids[2])):
        books = await office.books(held.id)
        assert (books.payments, books.units) == ((("APPROVED", None),), ((0, 2),))
        assert (books.reservation, books.tickets) == ("CONFIRMED", 2)
        [event] = await office.expired_events(held.id)
        assert str(event.correlation_id) == correlation_id
        audited = log_lines(worker, logger="ticketlab.audit", correlation_id=correlation_id)
        assert [line["event"] for line in audited] == ["payment.approved", "reservation.confirmed"]
        assert {line["action"] for line in audited} == {"payment.process"}

    books = await office.books(broken.id)
    assert (books.payments, books.reservation) == ((("PENDING", None),), "HELD")
    assert (books.units, books.tickets, books.outbox) == (((1, 0),), 0, ())
    [failed] = log_lines(worker, level="error")
    assert (failed["event"], failed["exc_type"]) == ("task.failed", "RuntimeError")
    assert failed["attempt"] == 1  # a bug is not retried
    assert log_lines(worker, logger="ticketlab.audit", correlation_id=ids[1]) == []
    queues = broker.ctl("list_queues", "--vhost", "ticketlab", "name", "messages")
    left = dict(line.split() for line in queues.splitlines()[1:])
    assert (left["dead_letter"], left["payments"]) == ("1", "0")
    assert log_lines(worker, level="critical") == []
    assert _running(worker)
