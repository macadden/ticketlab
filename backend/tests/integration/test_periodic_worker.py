"""Beat and the tasks it sends, in the production image (05-async.md; ADR 0018)."""

import asyncio
from collections.abc import Iterator
from datetime import timedelta

import pytest
from testcontainers.core.container import DockerContainer

from app.infrastructure.celery_config import (
    BEAT_SCHEDULE,
    RECONCILE_STOCK,
    SWEEP_EXPIRED_RESERVATIONS,
    create_producer_app,
    dead_letter_queue,
)
from tests.compose import compose_services
from tests.containers import RabbitServer, rabbitmq_server
from tests.integration.box_office import eventually, open_box_office
from tests.integration.conftest import Stack
from tests.integration.workers import (
    PROBE_DIR,
    broker_env,
    log_lines,
    output,
    running_worker,
    throwaway_env,
)
from tests.ryuk import start_ryuk


@pytest.fixture
def broker() -> Iterator[RabbitServer]:
    with rabbitmq_server() as server:
        yield server


def _depths(broker: RabbitServer) -> dict[str, int]:
    lines = broker.ctl("list_queues", "--vhost", "ticketlab", "name", "messages").splitlines()
    return {name: int(depth) for name, depth in (line.split() for line in lines[1:])}


@pytest.mark.runtime
async def test_the_sweep_recovers_a_lost_timer(
    migrated_stack: Stack, broker: RabbitServer, backend_image: str
) -> None:
    async with open_box_office(migrated_stack.settings) as office:
        event_id, [ticket] = await office.event(10)
        buyer = await office.buyer()
        real, office.clock = office.clock, lambda: real() - timedelta(minutes=12)
        # The dispatcher of BoxOffice sends nothing: this timer is lost.
        reservation = (await office.reserve(buyer, event_id, {ticket: 2})).reservation
        assert await office.state(ticket) == (2, 8)

        env = migrated_stack.container_env() | broker_env(broker)
        with running_worker(backend_image, env, network=migrated_stack.network) as worker:
            producer = create_producer_app(broker.settings)
            for name in (SWEEP_EXPIRED_RESERVATIONS, RECONCILE_STOCK):  # as Beat sends them
                entry = BEAT_SCHEDULE[name]
                await asyncio.to_thread(producer.send_task, entry["task"], **entry["options"])
            producer.close()

            async def expired() -> bool:
                about = {"event": "reservation.expired", "resource_id": str(reservation.id)}
                return bool(log_lines(worker, **about))

            await eventually(expired, timeout_s=30, every_s=0.2)
            await office.wait_for_counter(ticket, 10)
            assert await office.held(ticket) == 0
            assert await office.abandoned(buyer, event_id) == 1

            async def both_finished() -> bool:
                done = log_lines(worker, queue="periodic", outcome="success")
                names = {line["task_name"] for line in done if line["event"].startswith("task.")}
                return names == {SWEEP_EXPIRED_RESERVATIONS, RECONCILE_STOCK}

            await eventually(both_finished, every_s=0.2)
            [swept] = log_lines(worker, event="reservation.sweep_enqueued")
            assert swept["count"] >= 1  # other tests leave overdue holds in this database
            assert log_lines(worker, event="task.failed") == []


@pytest.fixture
def beat(broker: RabbitServer, backend_image: str) -> Iterator[DockerContainer]:
    """The command of Compose, with the periods cut to one second. No worker, and neither
    PostgreSQL nor Redis can be reached."""
    with broker.connection() as connection:
        dead_letter_queue()(connection.channel()).declare()  # Beat alone does not create it
    service = compose_services()["beat"]
    command = [part.replace("app.worker.celery_app", "beat_probe") for part in service["command"]]
    container = (
        DockerContainer(backend_image)
        .with_kwargs(
            extra_hosts={"host.docker.internal": "host-gateway"}, mem_limit=service["mem_limit"]
        )
        .with_volume_mapping(str(PROBE_DIR), "/probe", "ro")
        .with_env("PYTHONPATH", "/probe")
        .with_command(command)
    )
    for name, value in throwaway_env(broker).items():
        container = container.with_env(name, value)
    start_ryuk()
    with container:
        yield container


async def test_beat_alone_publishes_and_leaves_nothing_behind(
    beat: DockerContainer, broker: RabbitServer
) -> None:
    async def published() -> bool:
        return _depths(broker).get("periodic", 0) > 0

    await eventually(published, timeout_s=60, every_s=0.5)
    await asyncio.sleep(10)  # 10 more of each task, which expire after 1 s each
    depths = _depths(broker)
    assert depths["periodic"] <= 2 * len(BEAT_SCHEDULE), output(beat)[-2000:]
    assert depths["dead_letter"] == 0

    [_, check] = compose_services()["beat"]["healthcheck"]["test"]
    exit_code, answer = beat.exec(["sh", "-c", check.replace("$$", "$")])
    assert exit_code == 0, answer.decode()
    exit_code, user = beat.exec(["id", "-u"])
    assert user.decode().strip() == "10001"
    state = beat.get_wrapped_container()
    state.reload()
    assert (state.status, state.attrs["State"]["OOMKilled"]) == ("running", False)
