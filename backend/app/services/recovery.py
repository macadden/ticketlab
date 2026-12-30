"""Periodic repairs run by Beat (docs/spec/05-async.md, "Tasks"; ADR 0016, 0017, 0019).

All stop at the first infrastructure failure and return it with what they did before, so the task
can log the work done and then fail once. The next run starts again.
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from app.ports.errors import InfrastructureError
from app.ports.persistence import Transactions
from app.ports.stock import StockCounter
from app.ports.tasks import TaskDispatcher

type Clock = Callable[[], datetime]

# Longer than the 31 s a healthy short hold can take (ADR 0016), so finding one means that a timer
# was lost or delayed.
SWEEP_MARGIN = timedelta(seconds=60)
SWEEP_LIMIT = 500
PAYMENT_SWEEP_LIMIT = 100


@dataclass(frozen=True, slots=True)
class SweepResult:
    enqueued: int  # confirmed by the broker
    failure: InfrastructureError | None = None


class SweepExpiredReservations:
    """Send expire_reservation again for the holds whose timer never came."""

    def __init__(self, transactions: Transactions, tasks: TaskDispatcher, clock: Clock) -> None:
        self._transactions = transactions
        self._tasks = tasks
        self._clock = clock

    async def execute(self) -> SweepResult:
        async with self._transactions() as uow:
            overdue = await uow.reservations.overdue_ids(
                self._clock() - SWEEP_MARGIN, limit=SWEEP_LIMIT
            )
        # The transaction is over: a slow broker must not hold it.
        for enqueued, reservation_id in enumerate(overdue):
            try:
                await self._tasks.expire_reservation(reservation_id, delay=timedelta(0))
            except InfrastructureError as exc:
                # Each publish may take 5 s to fail: 500 of them would hold a worker 40 minutes.
                return SweepResult(enqueued, exc)
        return SweepResult(len(overdue))


class SweepUnappliedPayments:
    """Send process_payment again for the stored decisions that nobody has applied (ADR 0019).

    A payment that was sent moves back, each time further, so the ones that always fail cannot
    take every place of a run and keep the others waiting. It never gives up on any.
    """

    def __init__(self, transactions: Transactions, tasks: TaskDispatcher, clock: Clock) -> None:
        self._transactions = transactions
        self._tasks = tasks
        self._clock = clock

    async def execute(self) -> SweepResult:
        async with self._transactions() as uow:
            due = await uow.payments.due_ids(self._clock(), limit=PAYMENT_SWEEP_LIMIT)
        enqueued = 0
        try:
            for payment_id in due:
                await self._tasks.process_payment(payment_id)
                enqueued += 1
                # Only after the broker confirmed it: a payment that was not sent stays due.
                await self._move_back(payment_id)
        except InfrastructureError as exc:
            return SweepResult(enqueued, exc)
        return SweepResult(enqueued)

    async def _move_back(self, payment_id: uuid.UUID) -> None:
        # One transaction each: a failure loses nothing about the payments sent before it.
        async with self._transactions() as uow:
            await uow.payments.move_back(payment_id, now=self._clock())


@dataclass(frozen=True, slots=True)
class StockCorrection:
    ticket_type_id: uuid.UUID
    delta: int  # units added to the Redis counter; negative when removed


@dataclass(frozen=True, slots=True)
class ReconcileResult:
    corrections: tuple[StockCorrection, ...] = ()
    failure: InfrastructureError | None = None


class ReconcileStock:
    """Bring the Redis counters back to what PostgreSQL says, without undoing work in flight."""

    def __init__(self, transactions: Transactions, stock: StockCounter, clock: Clock) -> None:
        self._transactions = transactions
        self._stock = stock
        self._clock = clock

    async def execute(self) -> ReconcileResult:
        """No corrections when another run holds the lock."""
        corrections: list[StockCorrection] = []
        try:
            token = await self._stock.lock_reconcile()
            if token is None:
                return ReconcileResult()
            try:
                async with self._transactions() as uow:
                    ticket_type_ids = await uow.events.open_ticket_type_ids(self._clock())
                for ticket_type_id in ticket_type_ids:
                    delta = await self._reconcile(ticket_type_id)
                    if delta != 0:
                        corrections.append(StockCorrection(ticket_type_id, delta))
            finally:
                await self._stock.unlock_reconcile(token)
        except InfrastructureError as exc:
            return ReconcileResult(tuple(corrections), exc)
        return ReconcileResult(tuple(corrections))

    async def _reconcile(self, ticket_type_id: uuid.UUID) -> int:
        # The marker before PostgreSQL, never after: a release that ends between the two reads would
        # otherwise leave an old `available` that looks current, and its units would be hidden.
        marker = await self._stock.marker(ticket_type_id)
        async with self._transactions() as uow:
            available = await uow.events.available_units(ticket_type_id)
        if available is None:
            return 0
        return await self._stock.correct(ticket_type_id, available=available, marker=marker)
