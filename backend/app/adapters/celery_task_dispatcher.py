"""TaskDispatcher over Celery and RabbitMQ (docs/spec/05-async.md, "Publishing"; ADR 0015).

One adapter for both runtimes. It publishes by task name, so it never imports app.worker.
"""

import asyncio
import contextlib
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from functools import partial

import amqp.exceptions
import kombu.exceptions
import structlog
from celery import Celery
from kombu import pools
from kombu.resource import Resource

from app.infrastructure.celery_config import (
    BROKER_POOL_LIMIT,
    CORRELATION_HEADER,
    EXPIRE_RESERVATION,
    PRODUCER_TIMEOUT_S,
)
from app.ports.errors import DependencyUnavailable

# Longer than the slowest publish measured (about 4 s, RabbitMQ under a memory alarm), so it only
# acts on a publish still waiting for a thread.
PUBLISH_TIMEOUT_S = 5.0
CLOSE_TIMEOUT_S = 2.0

_BROKER_ERRORS = (
    kombu.exceptions.KombuError,
    amqp.exceptions.AMQPError,
    amqp.exceptions.MessageNacked,  # not an AMQPError
    OSError,
    TimeoutError,
)


def _correlation_headers() -> dict[str, str]:
    context = structlog.contextvars.get_contextvars()
    correlation_id = context.get("correlation_id") or context.get("request_id")
    return {} if correlation_id is None else {CORRELATION_HEADER: str(correlation_id)}


class CeleryTaskDispatcher:
    """Owns `app` (create_producer_app) and closes it. One live instance per process and broker:
    kombu shares its pools between apps with the same settings, and aclose() closes them."""

    def __init__(self, app: Celery) -> None:
        self._app = app
        # Built now, with no I/O and before any thread: Celery builds it lazily without a lock and
        # sets kombu's limit in the middle, so two first publishes at once could raise "Can't shrink
        # pool when in use", and one still running at close could register a pool nobody closes.
        _ = app.producer_pool
        # Its own threads: publishes stuck on a sick broker must not fill the default executor,
        # which asyncio.to_thread shares with the readiness check and other adapters. As many
        # threads as pooled connections, so a thread never waits for a connection.
        self._executor = ThreadPoolExecutor(BROKER_POOL_LIMIT, thread_name_prefix="publish")

    async def expire_reservation(self, reservation_id: uuid.UUID, *, delay: timedelta) -> None:
        await self._publish(EXPIRE_RESERVATION, str(reservation_id), delay=delay)

    async def _publish(self, name: str, *args: str, delay: timedelta) -> None:
        send = partial(
            self._app.send_task,
            name,
            args=args,
            countdown=max(0.0, delay.total_seconds()),
            # Read here: run_in_executor does not copy the context variables to its thread.
            headers=_correlation_headers(),
            ignore_result=True,
            # Without it RabbitMQ confirms, and drops, a message whose queue does not exist.
            mandatory=True,
            timeout=PRODUCER_TIMEOUT_S,
            confirm_timeout=PRODUCER_TIMEOUT_S,
        )
        try:
            await self._in_thread(send, PUBLISH_TIMEOUT_S)
        except _BROKER_ERRORS as exc:
            raise DependencyUnavailable(log_context={"dependency": "rabbitmq"}) from exc

    async def _in_thread(self, call: Callable[[], object], timeout_s: float) -> None:
        # On timeout a queued call is cancelled; a running one ends by its own socket timeouts.
        async with asyncio.timeout(timeout_s):
            await asyncio.get_running_loop().run_in_executor(self._executor, call)

    async def aclose(self) -> None:
        # Forgetting the pools does no I/O, so it always happens, even with every thread stuck.
        forgotten = self._forget_pools()
        try:
            # On timeout the stuck threads end by their own socket timeouts.
            with contextlib.suppress(TimeoutError):
                await self._in_thread(partial(_close, forgotten), CLOSE_TIMEOUT_S)
        finally:
            self._executor.shutdown(wait=False, cancel_futures=True)
            self._app.close()

    def _forget_pools(self) -> list[Resource]:
        """Remove this app's pools from kombu's process-global registry, keyed by broker settings.

        A closed pool left there would be handed to the next app with the same settings, whose
        publishes would then fail with "Acquire on closed pool". Never pools.reset(): it closes the
        pools of every app.
        """
        key = self._app.connection_for_write()
        forgotten: list[Resource] = []
        for registry in (pools.producers, pools.connections):
            # `[]` and `del` hash the connection by its settings; `in` and pop() do not.
            forgotten.append(registry[key])
            del registry[key]
        return forgotten


def _close(forgotten: list[Resource]) -> None:
    for pool in forgotten:
        pool.force_close_all()
