"""Reservation tasks (docs/spec/05-async.md, "Tasks")."""

import time
import uuid

import structlog

from app.domain.ids import parse_id
from app.infrastructure.celery_config import EXPIRE_RESERVATION, MAX_COUNTDOWN_S
from app.infrastructure.clock import utc_now
from app.infrastructure.container import Infrastructure
from app.infrastructure.db.unit_of_work import SqlTransactions
from app.infrastructure.errors import DependencyUnavailable, TransactionAborted
from app.infrastructure.logging import LogEvent
from app.services.reservations import ExpireReservation
from app.worker.celery_app import celery_app
from app.worker.runtime import current_runtime

log = structlog.get_logger(__name__)


async def _expire(infrastructure: Infrastructure, reservation_id: uuid.UUID) -> bool:
    resources = infrastructure.resources
    # Bound by task_prerun; the outbox row carries it to the event consumers (14-logging.md).
    correlation_id = structlog.contextvars.get_contextvars().get("correlation_id")
    async with resources.sessions() as session:
        service = ExpireReservation(
            SqlTransactions(
                session,
                correlation_id=None if correlation_id is None else parse_id(correlation_id),
            ),
            infrastructure.audit_trail,
            resources.stock,
            resources.tasks,
            infrastructure.failure_log,
            utc_now,
        )
        return await service.execute(reservation_id)


@celery_app.task(
    name=EXPIRE_RESERVATION,
    autoretry_for=(DependencyUnavailable, TransactionAborted),
    max_retries=3,
    retry_backoff=True,
    retry_backoff_max=MAX_COUNTDOWN_S,
    retry_jitter=True,
)
def expire_reservation(reservation_id: str) -> None:
    started = time.perf_counter()
    runtime = current_runtime()
    expired = runtime.run(_expire(runtime.infrastructure, parse_id(reservation_id)))
    duration_ms = round((time.perf_counter() - started) * 1000, 1)
    if expired:
        log.info(LogEvent.TASK_SUCCEEDED, outcome="success", duration_ms=duration_ms)
    else:
        log.info(LogEvent.TASK_NOOP, outcome="success", duration_ms=duration_ms)
