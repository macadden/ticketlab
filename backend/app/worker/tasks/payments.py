"""Payment tasks (docs/spec/05-async.md, "Tasks")."""

import time
import uuid

import structlog

from app.domain.ids import parse_id
from app.infrastructure.celery_config import (
    LOST_PROCESS_DELAY_S,
    MAX_COUNTDOWN_S,
    PROCESS_PAYMENT,
    SWEEP_UNAPPLIED_PAYMENTS,
)
from app.infrastructure.clock import utc_now
from app.infrastructure.container import Infrastructure
from app.infrastructure.db.unit_of_work import SqlTransactions
from app.infrastructure.errors import DependencyUnavailable, TransactionAborted
from app.infrastructure.logging import LogEvent
from app.services.payments import ProcessPayment
from app.services.recovery import SweepResult, SweepUnappliedPayments
from app.worker.celery_app import celery_app
from app.worker.runtime import current_runtime
from app.worker.task_logging import log_outcome

log = structlog.get_logger(__name__)


async def _process(infrastructure: Infrastructure, payment_id: uuid.UUID) -> bool:
    # Bound by task_prerun; the outbox row carries it to the event consumers (14-logging.md).
    correlation_id = structlog.contextvars.get_contextvars().get("correlation_id")
    async with infrastructure.resources.sessions() as session:
        service = ProcessPayment(
            SqlTransactions(
                session,
                correlation_id=None if correlation_id is None else parse_id(correlation_id),
            ),
            infrastructure.audit_trail,
            utc_now,
        )
        return await service.execute(payment_id)


@celery_app.task(
    name=PROCESS_PAYMENT,
    autoretry_for=(DependencyUnavailable, TransactionAborted),
    max_retries=3,
    default_retry_delay=LOST_PROCESS_DELAY_S,
    retry_backoff=True,
    retry_backoff_max=MAX_COUNTDOWN_S,
    retry_jitter=True,
)
def process_payment(payment_id: str) -> None:
    started = time.perf_counter()
    runtime = current_runtime()
    applied = runtime.run(_process(runtime.infrastructure, parse_id(payment_id)))
    log_outcome(changed=applied, started=started)


async def _sweep(infrastructure: Infrastructure) -> SweepResult:
    resources = infrastructure.resources
    async with resources.sessions() as session:
        service = SweepUnappliedPayments(SqlTransactions(session), resources.tasks, utc_now)
        return await service.execute()


@celery_app.task(
    name=SWEEP_UNAPPLIED_PAYMENTS, max_retries=0, default_retry_delay=LOST_PROCESS_DELAY_S
)
def sweep_unapplied_payments() -> None:
    started = time.perf_counter()
    runtime = current_runtime()
    result = runtime.run(_sweep(runtime.infrastructure))
    if result.enqueued:
        log.info(LogEvent.PAYMENT_SWEEP_ENQUEUED, outcome="success", count=result.enqueued)
    if result.failure is not None:
        raise result.failure  # logged once, as task.failed; the next run sends the rest
    log_outcome(changed=result.enqueued > 0, started=started)
