"""The reservation services over real PostgreSQL and Redis, with data written to the tables.

The broker is the in-memory dispatcher: the real one has its own tests. `BoxOffice` reads the state
with its own connections, so it also works when the services go through a LossyProxy.
"""

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import insert, select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.adapters.redis_abandonment_counter import abandonment_key
from app.adapters.redis_stock_counter import RedisStockCounter, stock_key
from app.domain.events import EventStatus
from app.domain.ids import new_id
from app.domain.reservations import ReservationLine, ReservationStatus
from app.domain.users import User
from app.infrastructure.container import Infrastructure, build_infrastructure
from app.infrastructure.db.engine import create_app_engine
from app.infrastructure.db.models import (
    EventRow,
    OutboxEventRow,
    ReservationRow,
    TicketTypeRow,
    UserRow,
)
from app.infrastructure.db.unit_of_work import SqlTransactions
from app.infrastructure.redis_client import create_redis
from app.infrastructure.settings import Settings
from app.ports.abandonment import AbandonmentCounter
from app.ports.stock import StockCounter
from app.services.guards import AbandonmentGuard
from app.services.recovery import (
    ReconcileResult,
    ReconcileStock,
    SweepExpiredReservations,
    SweepResult,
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

    async def sweep(self) -> SweepResult:
        async with self.infrastructure.resources.sessions() as session:
            return await SweepExpiredReservations(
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
