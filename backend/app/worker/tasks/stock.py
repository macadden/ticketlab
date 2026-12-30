"""Stock tasks (docs/spec/05-async.md, "Tasks"; ADR 0017)."""

import time

import structlog

from app.infrastructure.celery_config import LOST_PROCESS_DELAY_S, RECONCILE_STOCK
from app.infrastructure.clock import utc_now
from app.infrastructure.container import Infrastructure
from app.infrastructure.db.unit_of_work import SqlTransactions
from app.infrastructure.logging import LogEvent
from app.services.recovery import ReconcileResult, ReconcileStock
from app.worker.celery_app import celery_app
from app.worker.runtime import current_runtime
from app.worker.task_logging import log_outcome

log = structlog.get_logger(__name__)


async def _reconcile(infrastructure: Infrastructure) -> ReconcileResult:
    resources = infrastructure.resources
    async with resources.sessions() as session:
        service = ReconcileStock(SqlTransactions(session), resources.stock, utc_now)
        return await service.execute()


@celery_app.task(name=RECONCILE_STOCK, max_retries=0, default_retry_delay=LOST_PROCESS_DELAY_S)
def reconcile_stock() -> None:
    started = time.perf_counter()
    runtime = current_runtime()
    result = runtime.run(_reconcile(runtime.infrastructure))
    for correction in result.corrections:
        log.warning(
            LogEvent.STOCK_DRIFT_CORRECTED,
            outcome="success",
            ticket_type_id=str(correction.ticket_type_id),
            delta=correction.delta,
        )
    if result.failure is not None:
        raise result.failure  # logged once, as task.failed; the next run starts again
    log_outcome(changed=bool(result.corrections), started=started)
