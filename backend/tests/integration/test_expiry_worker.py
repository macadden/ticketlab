"""A reservation expires in the real worker, from the API request to the released stock."""

import asyncio
from collections.abc import AsyncIterator, Iterator
from datetime import datetime, timedelta

import pytest
import structlog
from testcontainers.core.container import DockerContainer

from app.domain.ids import new_id
from app.domain.reservations import HOLD_DURATION
from tests.containers import RabbitServer, rabbitmq_server
from tests.integration.box_office import eventually, now, open_box_office
from tests.integration.conftest import Api, Stack, random_peer, running_api
from tests.integration.lossy_proxy import LossyProxy, lossy_proxy
from tests.integration.workers import broker_env, log_lines, running_worker


@pytest.fixture(scope="module")
def worker(migrated_stack: Stack, backend_image: str) -> Iterator[DockerContainer]:
    env = migrated_stack.container_env()
    with running_worker(backend_image, env, network=migrated_stack.network) as container:
        yield container


@pytest.mark.scenario
@pytest.mark.logging
async def test_expiry(api: Api, migrated_stack: Stack, worker: DockerContainer) -> None:
    async with open_box_office(migrated_stack.settings) as office:
        # The hold ends when the event starts, so no production setting has to be shortened.
        event_id, [ticket] = await office.event(10, starts_at=now() + timedelta(seconds=5))
        buyer = api.auth(f"{new_id()}@example.com")
        created = await api.client.post(
            "/api/v1/reservations",
            json={
                "event_id": str(event_id),
                "items": [{"ticket_type_id": str(ticket), "quantity": 2}],
            },
            headers={**buyer, "Idempotency-Key": "k"},
        )
        assert created.status_code == 201, created.text
        assert await office.state(ticket) == (2, 8)
        url = f"/api/v1/reservations/{created.json()['id']}"

        async def expired() -> bool:
            read = await api.client.get(url, headers=buyer)
            return bool(read.json()["status"] == "EXPIRED")

        # One 30 s round of expiry_tick is the bound for a hold shorter than that (ADR 0016).
        await eventually(expired, timeout_s=45, every_s=1)
        await office.wait_for_counter(ticket, 10)
        assert await office.held(ticket) == 0
        [event] = await office.expired_events(created.json()["id"])

    # 14-logging.md, "Correlation": the request that made the hold is found from its expiry.
    request_id = created.headers["X-Request-ID"]
    assert str(event.correlation_id) == request_id

    async def logged() -> bool:
        return bool(log_lines(worker, correlation_id=request_id, event="task.succeeded"))

    await eventually(logged, every_s=0.2)
    [audited] = log_lines(worker, correlation_id=request_id, event="reservation.expired")
    [finished] = log_lines(worker, correlation_id=request_id, event="task.succeeded")
    assert audited["resource_id"] == created.json()["id"]
    assert audited["actor_type"] == "system"
    assert finished["task_name"] == "expire_reservation"
    assert finished["duration_ms"] > 0


@pytest.mark.runtime
async def test_an_unknown_reservation_is_a_noop(api: Api, worker: DockerContainer) -> None:
    # R-01 (13-runtime.md) with the real task, and the path of a delay already over.
    correlation_id = str(new_id())
    with structlog.contextvars.bound_contextvars(correlation_id=correlation_id):
        await api.infrastructure.resources.tasks.expire_reservation(new_id(), delay=timedelta(0))

    async def finished() -> bool:
        return bool(log_lines(worker, correlation_id=correlation_id, event="task.noop"))

    await eventually(finished, every_s=0.2)


@pytest.fixture
def broker() -> Iterator[RabbitServer]:
    """Its own broker: the timers left here must not reach the tests that share the stack's."""
    with rabbitmq_server() as server:
        policy = ("ticks", "^expiry_tick$", '{"message-ttl":1000}')
        server.ctl("set_policy", "--vhost", "ticketlab", "--apply-to", "queues", *policy)
        yield server


@pytest.fixture
def own_worker(
    migrated_stack: Stack, broker: RabbitServer, backend_image: str
) -> Iterator[DockerContainer]:
    env = migrated_stack.container_env() | broker_env(broker)
    with running_worker(backend_image, env, network=migrated_stack.network) as container:
        yield container


@pytest.fixture
async def own_api(migrated_stack: Stack, broker: RabbitServer) -> AsyncIterator[Api]:
    rabbit = ("rabbitmq_host", "rabbitmq_port", "rabbitmq_password")
    changes = {name: getattr(broker.settings, name) for name in rabbit}
    async with running_api(
        migrated_stack.settings.model_copy(update=changes), random_peer()
    ) as running:
        yield running


@pytest.mark.logging
async def test_a_short_hold_behind_many_full_ones_expires_after_several_ticks(
    own_api: Api, migrated_stack: Stack, own_worker: DockerContainer
) -> None:
    api, worker = own_api, own_worker
    tasks = api.infrastructure.resources.tasks
    for _ in range(100):
        await tasks.expire_reservation(new_id(), delay=HOLD_DURATION)
    async with open_box_office(migrated_stack.settings) as office:
        starts_at = now() + timedelta(seconds=6)
        event_id, [ticket] = await office.event(10, starts_at=starts_at)
        created = await api.client.post(
            "/api/v1/reservations",
            json={
                "event_id": str(event_id),
                "items": [{"ticket_type_id": str(ticket), "quantity": 2}],
            },
            headers={**api.auth(f"{new_id()}@example.com"), "Idempotency-Key": "k"},
        )
        assert created.status_code == 201, created.text
        reservation_id = created.json()["id"]
        about_it = {"correlation_id": created.headers["X-Request-ID"]}

        async def expired() -> bool:
            return bool(log_lines(worker, event="task.succeeded", **about_it))

        # The hold, one tick and some slack; behind a full hold it would take ten minutes.
        await eventually(expired, timeout_s=15, every_s=0.2)
        assert await office.state(ticket) == (0, 10)
        assert len(await office.expired_events(reservation_id)) == 1
    # Every tick kept the correlation id, and only the last one acted.
    assert len(log_lines(worker, event="task.noop", **about_it)) >= 3
    [audited] = log_lines(worker, event="reservation.expired", resource_id=reservation_id)
    assert datetime.fromisoformat(audited["timestamp"]) >= starts_at


async def test_a_hold_that_ticks_through_a_memory_alarm_expires_once(
    own_api: Api, migrated_stack: Stack, broker: RabbitServer, own_worker: DockerContainer
) -> None:
    # The task sends itself again through the dispatcher, whose publishes do time out.
    async with open_box_office(migrated_stack.settings) as office:
        event_id, [ticket] = await office.event(10, starts_at=now() + timedelta(seconds=10))
        async with open_box_office(own_api.settings) as sender:
            sender.tasks = sender.infrastructure.resources.tasks
            created = await sender.reserve(await office.buyer(), event_id, {ticket: 2})
        broker.ctl("set_vm_memory_high_watermark", "0.00001")
        await asyncio.sleep(15)
        broker.ctl("set_vm_memory_high_watermark", "0.6")
        await office.wait_for_counter(ticket, 10, timeout_s=40)
        assert await office.held(ticket) == 0
        assert len(await office.expired_events(created.reservation.id)) == 1
    queues = broker.ctl("list_queues", "--vhost", "ticketlab", "name", "messages")
    assert dict(line.split() for line in queues.splitlines()[1:])["dead_letter"] == "0"
    assert log_lines(own_worker, event="task.failed") == []


@pytest.fixture
async def database_proxy(migrated_stack: Stack) -> AsyncIterator[LossyProxy]:
    settings = migrated_stack.settings
    # Not on the loopback: the worker's container has to reach it.
    async with lossy_proxy(settings.db_host, settings.db_port, bind="0.0.0.0") as proxy:
        yield proxy


@pytest.fixture
def flaky_worker(
    migrated_stack: Stack, broker: RabbitServer, backend_image: str, database_proxy: LossyProxy
) -> Iterator[DockerContainer]:
    env = migrated_stack.container_env() | broker_env(broker)
    env["TICKETLAB_DB_HOST"] = "host.docker.internal"
    env["TICKETLAB_DB_PORT"] = str(database_proxy.port)
    with running_worker(backend_image, env, network=migrated_stack.network) as container:
        yield container


@pytest.mark.logging
async def test_an_expiry_with_an_unknown_commit_is_linked_to_its_retry(
    own_api: Api,
    migrated_stack: Stack,
    database_proxy: LossyProxy,
    flaky_worker: DockerContainer,
) -> None:
    api, worker = own_api, flaky_worker
    async with open_box_office(migrated_stack.settings) as office:
        event_id, [ticket] = await office.event(10, starts_at=now() + timedelta(seconds=5))
        database_proxy.lose_answer_after(b"INSERT INTO outbox_events", b"COMMIT")
        created = await api.client.post(
            "/api/v1/reservations",
            json={
                "event_id": str(event_id),
                "items": [{"ticket_type_id": str(ticket), "quantity": 2}],
            },
            headers={**api.auth(f"{new_id()}@example.com"), "Idempotency-Key": "k"},
        )
        assert created.status_code == 201, created.text
        reservation_id = created.json()["id"]
        about_it = {"correlation_id": created.headers["X-Request-ID"]}

        async def retried() -> bool:
            return bool(log_lines(worker, event="task.noop", attempt=2, **about_it))

        await eventually(retried, timeout_s=30, every_s=0.2)
        # The first COMMIT was stored. Nobody knew, so the units wait for reconcile_stock.
        assert await office.state(ticket) == (0, 8)
        assert len(await office.expired_events(reservation_id)) == 1
    [audited] = log_lines(worker, logger="ticketlab.audit", **about_it)
    expected = {
        "event": "commit.outcome_unknown",
        "outcome": "unknown",
        "level": "warning",
        "action": "reservation.expire",
        "actor_type": "system",
        "resource_type": "reservation",
        "resource_id": reservation_id,
        "attempt": 1,
    }
    assert expected.items() <= audited.items()
    [retry] = log_lines(worker, event="task.retry_scheduled", **about_it)
    assert retry["exc_type"] == "CommitOutcomeUnknown"
    assert log_lines(worker, event="reservation.expired", **about_it) == []
