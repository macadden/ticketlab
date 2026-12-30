"""TaskDispatcher port (docs/spec/02-architecture.md, "Ports and adapters"; ADR 0015)."""

import uuid
from datetime import timedelta
from typing import Protocol


class TaskDispatcher(Protocol):
    """Enqueue background tasks, after the commit of the change they follow.

    One typed method per task of docs/spec/05-async.md. Each raises DependencyUnavailable when the
    broker did not confirm the message in time. That is an unknown outcome, not a guarantee that
    nothing was sent; a duplicate is harmless because every task is idempotent. The calling service
    decides what the failure means.
    """

    async def expire_reservation(self, reservation_id: uuid.UUID, *, delay: timedelta) -> None:
        """Run expire_reservation once `delay` has passed, or earlier: the task sends itself again.

        With a healthy broker the last run comes at most about 31 s after `delay` (ADR 0016).
        """
        ...

    async def process_payment(self, payment_id: uuid.UUID) -> None:
        """Apply the stored decision of a payment. The message carries only its id (ADR 0019)."""
        ...
