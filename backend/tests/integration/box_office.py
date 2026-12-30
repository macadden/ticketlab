"""The reservation services over real PostgreSQL and Redis, with data written to the tables.

The broker is the in-memory dispatcher: the real one has its own tests. `BoxOffice` reads the state
with its own connections, so it also works when the services go through a LossyProxy.
"""

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Row, func, insert, select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.adapters.fake_payment_gateway import FakePaymentGateway
from app.adapters.redis_abandonment_counter import abandonment_key
from app.adapters.redis_stock_counter import RedisStockCounter, stock_key
from app.domain.events import EventStatus
from app.domain.ids import new_id
from app.domain.payments import DecisionStatus, PaymentResult
from app.domain.reservations import ReservationLine, ReservationStatus
from app.domain.users import User
from app.infrastructure.container import Infrastructure, build_infrastructure
from app.infrastructure.db.engine import create_app_engine
from app.infrastructure.db.models import (
    EventRow,
    OutboxEventRow,
    PaymentRow,
    ReservationItemRow,
    ReservationRow,
    TicketRow,
    TicketTypeRow,
    UserRow,
)
from app.infrastructure.db.unit_of_work import SqlTransactions
from app.infrastructure.redis_client import create_redis
from app.infrastructure.settings import Settings
from app.ports.abandonment import AbandonmentCounter
from app.ports.payments import PaymentGateway
from app.ports.stock import StockCounter
from app.services.guards import AbandonmentGuard
from app.services.payments import (
    Checkout,
    ProcessPayment,
    ReceivePaymentDecision,
    StartCheckout,
)
from app.services.recovery import (
    ReconcileResult,
    ReconcileStock,
    SweepExpiredReservations,
    SweepResult,
    SweepUnappliedPayments,
)
from app.services.reservations import (
    CancelReservation,
    ExpireReservation,
    ReservationDetails,
    ReservationRequest,
    ReserveTickets,
)
from tests.fakes.audit import InMemoryAuditTrail
from tests.fakes.failures import InMemoryFailureLog
from tests.fakes.tasks import InMemoryTaskDispatcher

LATER = timedelta(days=30)
PRICE = 1500
CARD = "f1" * 32  # a card fingerprint, easy to find in an output


def now() -> datetime:
    return datetime.now(UTC)


async def eventually(
    check: Callable[[], Awaitable[bool]], *, timeout_s: float = 10, every_s: float = 0.02
) -> None:
    async with asyncio.timeout(timeout_s):
        while True:
            if await check():
                return
            await asyncio.sleep(every_s)


@dataclass(frozen=True)
class Books:
    """Everything PostgreSQL holds about one reservation, as committed."""

    payments: tuple[tuple[str, str | None], ...]  # status and refund reason, oldest first
    reservation: str
    units: tuple[tuple[int, int], ...]  # held and sold of each of its ticket types, in id order
    tickets: int
    outbox: tuple[str, ...]


class BoxOffice:
    def __init__(self, settings: Settings, infrastructure: Infrastructure) -> None:
        self.infrastructure = infrastructure
        self.engine: AsyncEngine = create_app_engine(settings)  # direct, never through a proxy
        self.redis = create_redis(settings)
        self.stock: StockCounter = infrastructure.resources.stock
        self.abandonments: AbandonmentCounter = infrastructure.resources.abandonments
        self.audit = InMemoryAuditTrail()
        self.failures = InMemoryFailureLog()
        self.tasks: Any = InMemoryTaskDispatcher()
        self.gateway: PaymentGateway = FakePaymentGateway(enabled=True)
        self.clock: Callable[[], datetime] = now

    # --- Data ---------------------------------------------------------------------------------

    async def buyer(self, *, identity: str | None = None, issuer: str = "urn:test") -> User:
        user_id = new_id()
        user = User(user_id, f"{user_id}@example.com", identity or user_id.hex * 2)
        async with self.engine.begin() as db:
            await db.execute(
                insert(UserRow).values(
                    id=user.id,
                    auth_issuer=issuer,
                    auth_subject=str(user.id),
                    email=user.email,
                    identity_hash=user.identity_hash,
                )
            )
        return user

    async def event(
        self, *capacities: int, counters: bool = True, **columns: Any
    ) -> tuple[uuid.UUID, list[uuid.UUID]]:
        """An event on sale with one ticket type per capacity, their ids in ascending order."""
        organizer = await self.buyer()
        event_id, types = new_id(), sorted(new_id() for _ in capacities)
        values = {
            "id": event_id,
            "organizer_id": organizer.id,
            "title": "t",
            "description": "d",
            "city": "c",
            "venue": "v",
            "starts_at": now() + LATER,
            "status": EventStatus.PUBLISHED.value,
            **columns,
        }
        async with self.engine.begin() as db:
            await db.execute(insert(EventRow).values(**values))
            for number, (type_id, capacity) in enumerate(zip(types, capacities, strict=True)):
                await db.execute(
                    insert(TicketTypeRow).values(
                        id=type_id,
                        event_id=event_id,
                        name=f"Type {number}",
                        price_cents=PRICE,
                        capacity=capacity,
                    )
                )
        if counters:
            for type_id, capacity in zip(types, capacities, strict=True):
                await self.redis.set(stock_key(type_id), capacity)
        return event_id, types

    # --- Use cases ----------------------------------------------------------------------------

    async def reserve(
        self,
        buyer: User,
        event_id: uuid.UUID,
        units: Mapping[uuid.UUID, int],
        key: str | None = None,
    ) -> ReservationDetails:
        lines = tuple(ReservationLine(type_id, quantity) for type_id, quantity in units.items())
        request = ReservationRequest(event_id, lines, key or str(new_id()))
        async with self.infrastructure.resources.sessions() as session:
            return await ReserveTickets(
                SqlTransactions(session),
                self.audit,
                self.stock,
                self.tasks,
                self.failures,
                self.clock,
                guards=(AbandonmentGuard(self.abandonments),),
            ).execute(buyer, request)

    async def cancel(self, buyer: User, reservation_id: uuid.UUID) -> None:
        async with self.infrastructure.resources.sessions() as session:
            await CancelReservation(
                SqlTransactions(session), self.audit, self.stock, self.abandonments, self.failures
            ).execute(buyer, reservation_id)

    async def expire(self, reservation_id: uuid.UUID) -> bool:
        async with self.infrastructure.resources.sessions() as session:
            return await ExpireReservation(
                SqlTransactions(session),
                self.audit,
                self.stock,
                self.abandonments,
                self.tasks,
                self.failures,
                self.clock,
            ).execute(reservation_id)

    async def checkout(self, buyer: User, reservation_id: uuid.UUID) -> Checkout:
        async with self.infrastructure.resources.sessions() as session:
            return await StartCheckout(
                SqlTransactions(session), self.audit, self.gateway, self.clock
            ).execute(buyer.id, reservation_id)

    async def decide(self, decision: PaymentResult) -> None:
        async with self.infrastructure.resources.sessions() as session:
            await ReceivePaymentDecision(
                SqlTransactions(session), self.audit, self.tasks, self.failures, self.clock
            ).execute(decision)

    async def process(self, payment_id: uuid.UUID) -> bool:
        async with self.infrastructure.resources.sessions() as session:
            return await ProcessPayment(SqlTransactions(session), self.audit, self.clock).execute(
                payment_id
            )

    async def sweep(self) -> SweepResult:
        async with self.infrastructure.resources.sessions() as session:
            return await SweepExpiredReservations(
                SqlTransactions(session), self.tasks, self.clock
            ).execute()

    async def sweep_payments(self) -> SweepResult:
        async with self.infrastructure.resources.sessions() as session:
            return await SweepUnappliedPayments(
                SqlTransactions(session), self.tasks, self.clock
            ).execute()

    async def reconcile(
        self, *, drift_min_age: timedelta, clock: Callable[[], datetime]
    ) -> ReconcileResult:
        """`clock` chooses the events: only those that start after it."""
        stock = RedisStockCounter(self.infrastructure.resources.redis, drift_min_age=drift_min_age)
        async with self.infrastructure.resources.sessions() as session:
            return await ReconcileStock(SqlTransactions(session), stock, clock).execute()

    # --- State --------------------------------------------------------------------------------

    async def counter(self, type_id: uuid.UUID) -> int | None:
        value = await self.redis.get(stock_key(type_id))
        return None if value is None else int(value)

    async def held(self, type_id: uuid.UUID) -> int:
        async with self.engine.connect() as db:
            return (
                await db.scalars(select(TicketTypeRow.held).where(TicketTypeRow.id == type_id))
            ).one()

    async def state(self, type_id: uuid.UUID) -> tuple[int, int | None]:
        """Units held in PostgreSQL and units left in the Redis counter."""
        return await self.held(type_id), await self.counter(type_id)

    async def abandoned(self, buyer: User, event_id: uuid.UUID) -> int:
        """Reservations counted against the identity of `buyer` in this event (S-23)."""
        return int(await self.redis.get(abandonment_key(event_id, buyer.identity_hash)) or 0)

    async def statuses(self, buyer: User) -> list[ReservationStatus]:
        async with self.engine.connect() as db:
            rows = await db.scalars(
                select(ReservationRow.status)
                .where(ReservationRow.buyer_id == buyer.id)
                .order_by(ReservationRow.id)
            )
            return [ReservationStatus(row) for row in rows]

    async def payment(self, payment_id: uuid.UUID) -> Row[Any]:
        """Every column as committed now."""
        async with self.engine.connect() as db:
            table = PaymentRow.__table__
            return (await db.execute(select(table).where(table.c.id == payment_id))).one()

    async def payments_of(self, reservation_id: uuid.UUID) -> int:
        async with self.engine.connect() as db:
            query = select(func.count()).where(PaymentRow.reservation_id == reservation_id)
            return (await db.scalars(query)).one()

    async def approval(self, payment_id: uuid.UUID, **changes: Any) -> PaymentResult:
        """What the gateway sends when it approves this payment, with `changes`."""
        row = await self.payment(payment_id)
        values = {
            "provider_ref": row.provider_ref,
            "status": DecisionStatus.APPROVED,
            "amount_cents": row.amount_cents,
            "currency": row.currency,
            "payment_fingerprint": CARD,
            **changes,
        }
        return PaymentResult(**values)

    async def tickets_of(self, reservation_id: uuid.UUID) -> Sequence[Row[Any]]:
        async with self.engine.connect() as db:
            table = TicketRow.__table__
            query = select(table).where(table.c.reservation_id == reservation_id)
            return (await db.execute(query.order_by(table.c.ticket_type_id, table.c.id))).all()

    async def books(self, reservation_id: uuid.UUID) -> Books:
        async with self.engine.connect() as db:
            payments = await db.execute(
                select(PaymentRow.status, PaymentRow.refund_reason)
                .where(PaymentRow.reservation_id == reservation_id)
                .order_by(PaymentRow.id)
            )
            units = await db.execute(
                select(TicketTypeRow.held, TicketTypeRow.sold)
                .join(ReservationItemRow, ReservationItemRow.ticket_type_id == TicketTypeRow.id)
                .where(ReservationItemRow.reservation_id == reservation_id)
                .order_by(TicketTypeRow.id)
            )
            status = select(ReservationRow.status).where(ReservationRow.id == reservation_id)
            outbox = await db.scalars(
                select(OutboxEventRow.type)
                .where(OutboxEventRow.payload["reservation_id"].astext == str(reservation_id))
                .order_by(OutboxEventRow.id)
            )
            return Books(
                payments=tuple((row.status, row.refund_reason) for row in payments),
                reservation=(await db.scalars(status)).one(),
                units=tuple((row.held, row.sold) for row in units),
                tickets=len(await self.tickets_of(reservation_id)),
                outbox=tuple(outbox),
            )

    async def expired_events(self, reservation_id: uuid.UUID) -> list[OutboxEventRow]:
        payload_id = OutboxEventRow.payload["reservation_id"].astext
        async with self.infrastructure.resources.sessions() as session:
            query = select(OutboxEventRow).where(payload_id == str(reservation_id))
            return list(await session.scalars(query))

    async def advisory_locks(self) -> int:
        async with self.engine.connect() as db:
            query = "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'"
            return (await db.scalars(text(query))).one()

    async def wait_for_counter(self, type_id: uuid.UUID, units: int, timeout_s: float = 10) -> None:
        async def shows() -> bool:
            return await self.counter(type_id) == units

        await eventually(shows, timeout_s=timeout_s)

    async def wait_for_lock_waiters(self, count: int, query_like: str) -> None:
        """Until `count` sessions wait for a lock while running a query like this one."""
        waiting = text(
            "SELECT count(*) FROM pg_stat_activity"
            " WHERE wait_event_type = 'Lock' AND query LIKE :query"
        )

        async def queued() -> bool:
            async with self.engine.connect() as db:
                return await db.scalar(waiting, {"query": query_like}) == count

        await eventually(queued)

    async def _blocked_queries(self) -> list[str]:
        """What each session that waits for a lock is running, the longest wait first."""
        async with self.engine.connect() as db:
            rows = await db.scalars(
                text(
                    "SELECT query FROM pg_stat_activity"
                    " WHERE wait_event_type = 'Lock' ORDER BY query_start"
                )
            )
            return list(rows)

    async def wait_until_all_block(self, tasks: Sequence[asyncio.Task[Any]]) -> list[str]:
        """Their statements, once every one of them waits for a lock.

        Whatever the statement is: the caller checks it after the result, so code without its lock
        fails on the wrong result. A task that ends instead of waiting fails the test at once.
        """
        blocked: list[str] = []

        async def all_wait() -> bool:
            nonlocal blocked
            for task in tasks:
                assert not task.done(), f"it did not wait: {task}"
            blocked = await self._blocked_queries()
            return len(blocked) == len(tasks)

        await eventually(all_wait)
        return blocked

    async def without_waiting[T](self, operation: Coroutine[Any, Any, T]) -> T:
        """Its result; the test fails at once if it waits for any lock."""
        task = asyncio.create_task(operation)

        async def done() -> bool:
            if not task.done() and (blocked := await self._blocked_queries()):
                task.cancel()
                raise AssertionError(f"it waits for a lock: {blocked}")
            return task.done()

        await eventually(done)
        return await task

    async def aclose(self) -> None:
        await self.redis.aclose()
        await self.engine.dispose()


@asynccontextmanager
async def open_box_office(settings: Settings, **through_proxy: Any) -> AsyncIterator[BoxOffice]:
    """`through_proxy` overrides the settings of the services only (db_port, redis_port)."""
    infrastructure = build_infrastructure(settings.model_copy(update=through_proxy))
    await infrastructure.start()
    office = BoxOffice(settings, infrastructure)
    try:
        yield office
    finally:
        await office.aclose()
        await infrastructure.aclose()
