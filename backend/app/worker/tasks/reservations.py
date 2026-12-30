"""Reservation tasks (docs/spec/05-async.md, "Tasks")."""

import time
import uuid

import structlog

from app.domain.ids import parse_id
from app.infrastructure.celery_config import (
    EXPIRE_RESERVATION,
    LOST_PROCESS_DELAY_S,
    MAX_COUNTDOWN_S,
    SWEEP_EXPIRED_RESERVATIONS,
)
from app.infrastructure.clock import utc_now
from app.infrastructure.container import Infrastructure
from app.infrastructure.db.unit_of_work import SqlTransactions
from app.infrastructure.errors import DependencyUnavailable, TransactionAborted
from app.infrastructure.logging import LogEvent
from app.services.recovery import SweepExpiredReservations, SweepResult
from app.services.reservations import ExpireReservation
from app.worker.celery_app import celery_app
from app.worker.runtime import current_runtime
from app.worker.task_logging import log_outcome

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
            resources.abandonments,
            resources.tasks,
            infrastructure.failure_log,
            utc_now,
        )
        return await service.execute(reservation_id)


@celery_app.task(
    name=EXPIRE_RESERVATION,
    autoretry_for=(DependencyUnavailable, TransactionAborted),
    max_retries=3,
    default_retry_delay=LOST_PROCESS_DELAY_S,
    retry_backoff=True,
    retry_backoff_max=MAX_COUNTDOWN_S,
    retry_jitter=True,
)
def expire_reservation(reservation_id: str) -> None:
    started = time.perf_counter()
    runtime = current_runtime()
    expired = runtime.run(_expire(runtime.infrastructure, parse_id(reservation_id)))
    log_outcome(changed=expired, started=started)


async def _sweep(infrastructure: Infrastructure) -> SweepResult:
    resources = infrastructure.resources
    async with resources.sessions() as session:
        service = SweepExpiredReservations(SqlTransactions(session), resources.tasks, utc_now)
        return await service.execute()


@celery_app.task(
    name=SWEEP_EXPIRED_RESERVATIONS, max_retries=0, default_retry_delay=LOST_PROCESS_DELAY_S
)
def sweep_expired_reservations() -> None:
    started = time.perf_counter()
    runtime = current_runtime()
    result = runtime.run(_sweep(runtime.infrastructure))
    if result.enqueued:
        log.info(LogEvent.RESERVATION_SWEEP_ENQUEUED, outcome="success", count=result.enqueued)
    if result.failure is not None:
        raise result.failure  # logged once, as task.failed; the next run sends the rest
    log_outcome(changed=result.enqueued > 0, started=started)
