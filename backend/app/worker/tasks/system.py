"""System tasks."""

from app.infrastructure.celery_config import LOST_PROCESS_DELAY_S
from app.worker.celery_app import celery_app
from app.worker.runtime import current_runtime


@celery_app.task(name="noop", max_retries=0, default_retry_delay=LOST_PROCESS_DELAY_S)
def noop() -> None:
    """Verification task for the async execution model (ADR 0011); not a business task.

    It proves that this prefork child built its own asyncio.Runner, async engine and Redis client
    in worker_process_init, by running the dependency check (SELECT 1, Redis PING, broker connect)
    through them. No business logic, no service, no state: running it twice is harmless.
    See the noop row in docs/spec/05-async.md.
    """
    runtime = current_runtime()
    runtime.run(runtime.infrastructure.check_ready())
