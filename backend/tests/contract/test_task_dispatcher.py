"""TaskDispatcher contract: the Celery adapter (both runtimes) and the in-memory fake agree."""

import contextlib
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass
from datetime import timedelta

import pytest
from amqp.exceptions import NotFound

from app.adapters.celery_task_dispatcher import CeleryTaskDispatcher
from app.domain.ids import new_id
from app.infrastructure.celery_config import TASK_ROUTES, create_producer_app, wait_queues
from app.ports.errors import DependencyUnavailable
from app.ports.tasks import TaskDispatcher
from tests.containers import RabbitServer, rabbitmq_server
from tests.factories import make_settings
from tests.fakes.tasks import InMemoryTaskDispatcher

type Message = tuple[str, list[str], timedelta]


@dataclass
class Case:
    working: TaskDispatcher
    broken: TaskDispatcher
    messages: Callable[[], list[Message]]


@pytest.fixture(scope="module")
def broker() -> Iterator[RabbitServer]:
    with rabbitmq_server() as server:
        yield server


def _read_queues(broker: RabbitServer) -> list[Message]:
    """What was published, with the time its queue makes it wait."""
    waits = {queue.name: queue.queue_arguments["x-message-ttl"] for queue in wait_queues()}
    found: list[Message] = []
    with broker.connection() as connection:
        channel = connection.channel()
        for name, ttl_ms in {"default": 0, "payments": 0, **waits}.items():
            with contextlib.suppress(NotFound):
                while (message := connection.channel().basic_get(name, no_ack=True)) is not None:
                    assert message.headers["eta"] is None  # the worker would hold it (ADR 0016)
                    if name not in waits:
                        assert TASK_ROUTES[message.headers["task"]]["queue"] == name
                    args = channel.message_to_python(message).payload[0]
                    delay = timedelta(milliseconds=ttl_ms)
                    found.append((message.headers["task"], args, delay))
    return found


@pytest.fixture(params=["in_memory", pytest.param("celery", marks=pytest.mark.integration)])
async def case(request: pytest.FixtureRequest) -> AsyncIterator[Case]:
    if request.param == "in_memory":
        fake, down = InMemoryTaskDispatcher(), InMemoryTaskDispatcher()
        down.available = False
        yield Case(
            fake,
            down,
            lambda: [(d.task, [str(a) for a in d.args], d.delay) for d in fake.dispatched],
        )
        return
    broker: RabbitServer = request.getfixturevalue("broker")
    working = CeleryTaskDispatcher(create_producer_app(broker.settings))
    unreachable = CeleryTaskDispatcher(create_producer_app(make_settings("local")))
    yield Case(working, unreachable, lambda: _read_queues(broker))
    await working.aclose()
    await unreachable.aclose()


@pytest.mark.parametrize("seconds", [600, 0, -5])
async def test_expire_reservation_is_enqueued_once_with_its_delay(case: Case, seconds: int) -> None:
    reservation_id: uuid.UUID = new_id()
    await case.working.expire_reservation(reservation_id, delay=timedelta(seconds=seconds))
    [(task, args, delay)] = case.messages()
    assert (task, args) == ("expire_reservation", [str(reservation_id)])
    assert abs(delay - timedelta(seconds=max(0, seconds))) < timedelta(seconds=10)


async def test_process_payment_is_enqueued_at_once_with_only_the_id(case: Case) -> None:
    # The decision stays in PostgreSQL: a message must never carry the card fingerprint (S-26).
    payment_id = new_id()
    await case.working.process_payment(payment_id)
    assert case.messages() == [("process_payment", [str(payment_id)], timedelta(0))]


@pytest.mark.parametrize("task", ["expire_reservation", "process_payment"])
async def test_an_unreachable_broker_raises_dependency_unavailable(case: Case, task: str) -> None:
    with pytest.raises(DependencyUnavailable) as caught:
        if task == "process_payment":
            await case.broken.process_payment(new_id())
        else:
            await case.broken.expire_reservation(new_id(), delay=timedelta(0))
    assert caught.value.log_context == {"dependency": "rabbitmq"}
