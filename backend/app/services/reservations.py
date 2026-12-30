"""Reserve, read, cancel and expire (CU-06; F1 in docs/spec/04-flows.md).

Redis is a fast filter in front of PostgreSQL, which decides every limit. The Redis units are taken
before the transaction and given back only when it certainly stored nothing; after an unknown
outcome they stay taken and reconcile_stock corrects the counter.
"""

import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from app.domain.audit import (
    ActorType,
    AuditAction,
    AuditEvent,
    Operation,
    Outcome,
    ResourceType,
)
from app.domain.errors import (
    AuthzDenial,
    IdempotencyKeyReused,
    NotFound,
    ReservationAlreadyActive,
    StockUnavailable,
    TicketLabError,
    UnknownTicketType,
)
from app.domain.events import Event, TicketType
from app.domain.ids import new_id
from app.domain.outbox import reservation_expired
from app.domain.reservations import (
    Reservation,
    ReservationItem,
    ReservationLine,
    ReservationStatus,
    ensure_within_limit,
    hold_expiry,
    in_lock_order,
    request_fingerprint,
)
from app.domain.users import User
from app.ports.abandonment import AbandonmentCounter
from app.ports.audit import AuditTrail
from app.ports.errors import CommitOutcomeUnknown, DependencyUnavailable
from app.ports.failures import FailureLog
from app.ports.persistence import Transactions, UnitOfWork
from app.ports.stock import StockCounter, StockReply
from app.ports.tasks import TaskDispatcher
from app.services.changes import audited_change
from app.services.guards import ReservationGuard

type Clock = Callable[[], datetime]
type Units = Mapping[uuid.UUID, int]


@dataclass(frozen=True, slots=True)
class ReservationRequest:
    event_id: uuid.UUID
    lines: tuple[ReservationLine, ...]
    idempotency_key: str


@dataclass(frozen=True, slots=True)
class ReservationDetails:
    reservation: Reservation
    ticket_type_names: Mapping[uuid.UUID, str]
    server_time: datetime
    replayed: bool = False


def _names(ticket_types: Sequence[TicketType]) -> dict[uuid.UUID, str]:
    return {ticket_type.id: ticket_type.name for ticket_type in ticket_types}


class ReserveTickets:
    def __init__(
        self,
        transactions: Transactions,
        audit_trail: AuditTrail,
        stock: StockCounter,
        tasks: TaskDispatcher,
        failure_log: FailureLog,
        clock: Clock,
        guards: Sequence[ReservationGuard],
    ) -> None:
        self._transactions = transactions
        self._audit_trail = audit_trail
        self._stock = stock
        self._tasks = tasks
        self._failure_log = failure_log
        self._clock = clock
        self._guards = guards

    async def execute(self, buyer: User, request: ReservationRequest) -> ReservationDetails:
        fingerprint = request_fingerprint(request.event_id, request.lines)
        async with self._transactions() as uow:
            stored = await uow.reservations.by_key(buyer.id, request.idempotency_key)
            event = None if stored is not None else await uow.events.get(request.event_id)
            ticket_types = await uow.events.ticket_types(
                request.event_id if stored is None else stored.event_id
            )
        if stored is not None:
            return self._replay(stored, fingerprint, ticket_types)
        # After the lookup: a replay returns what is stored, even while the buyer is blocked.
        for guard in self._guards:
            await guard.check(buyer, request.event_id)
        sellable = _sellable_event(event, ticket_types, request)
        sellable.ensure_on_sale(self._clock())

        units = {line.ticket_type_id: line.quantity for line in in_lock_order(request.lines)}
        await self._take(sellable.id, units)
        commit_pending = False
        try:
            async with audited_change(self._transactions, self._audit_trail) as (uow, change):
                reservation, replayed = await self._hold(uow, buyer, sellable, request, fingerprint)
                if not replayed:
                    change.stores(
                        AuditEvent(
                            event=AuditAction.RESERVATION_CREATED,
                            operation=Operation.RESERVATION_CREATE,
                            outcome=Outcome.SUCCESS,
                            resource_type=ResourceType.RESERVATION,
                            resource_id=reservation.id,
                            fields={
                                "quantity": reservation.units,
                                "total_cents": reservation.total_cents,
                            },
                        )
                    )
                commit_pending = True
        except CommitOutcomeUnknown:
            raise  # it may be stored: the units stay taken
        except BaseException as exc:
            # Cancelled during COMMIT is unknown too; a TicketLabError there is a definite refusal.
            if not commit_pending or isinstance(exc, TicketLabError):
                await self._give_back(units)
            raise
        if replayed:
            await self._give_back(units)
            return self._replay(reservation, fingerprint, ticket_types)

        try:
            delay = reservation.expires_at - self._clock()
            await self._tasks.expire_reservation(reservation.id, delay=delay)
        except DependencyUnavailable as exc:
            # The hold is stored: sweep_expired_reservations finds it once it is overdue.
            self._failure_log.handled(exc)
        return ReservationDetails(reservation, _names(ticket_types), self._clock())

    async def _take(self, event_id: uuid.UUID, units: Units) -> None:
        reply = await self._stock.reserve(units)
        if reply is StockReply.COLD:
            async with self._transactions() as uow:
                ticket_types = await uow.events.ticket_types(event_id)
            await self._stock.initialise({t.id: t.available for t in ticket_types})
            reply = await self._stock.reserve(units)
        if reply is StockReply.COLD:
            raise DependencyUnavailable(log_context={"dependency": "redis"})
        if reply is StockReply.SHORT:
            raise StockUnavailable(log_context=_about(event_id))

    async def _hold(
        self,
        uow: UnitOfWork,
        buyer: User,
        event: Event,
        request: ReservationRequest,
        fingerprint: str,
    ) -> tuple[Reservation, bool]:
        """F1 step 7, in the lock order of 05-async.md. True: the key was already stored."""
        await uow.reservations.lock_identity(event.id, buyer.identity_hash)
        stored = await uow.reservations.by_key(buyer.id, request.idempotency_key)
        if stored is not None:
            return stored, True
        if await uow.reservations.lock_active(buyer.id, event.id):
            raise ReservationAlreadyActive(log_context=_about(event.id))
        # Read after the waits above: the event may have started in the meantime.
        now = self._clock()
        event.ensure_on_sale(now)
        requested = sum(line.quantity for line in request.lines)
        already = await uow.reservations.units_of_identity(event.id, buyer.identity_hash)
        ensure_within_limit(event.id, already, requested)
        items = []
        for line in in_lock_order(request.lines):
            price = await uow.events.hold_units(event.id, line.ticket_type_id, line.quantity)
            if price is None:
                raise StockUnavailable(log_context=_about(event.id))
            items.append(ReservationItem(line.ticket_type_id, line.quantity, price))
        reservation = Reservation(
            id=new_id(),
            buyer_id=buyer.id,
            event_id=event.id,
            created_at=now,
            expires_at=hold_expiry(now, event.starts_at),
            items=tuple(items),
            idempotency_key=request.idempotency_key,
            idempotency_fingerprint=fingerprint,
        )
        await uow.reservations.add(reservation)
        return reservation, False

    async def _give_back(self, units: Units) -> None:
        try:
            await self._stock.release(units)
        except DependencyUnavailable as exc:
            # The buyer gets the answer that caused the release; reconcile_stock fixes the counter.
            self._failure_log.handled(exc)

    def _replay(
        self, stored: Reservation, fingerprint: str, ticket_types: Sequence[TicketType]
    ) -> ReservationDetails:
        if stored.idempotency_fingerprint != fingerprint:
            raise IdempotencyKeyReused(
                log_context={
                    "resource_type": ResourceType.RESERVATION.value,
                    "resource_id": str(stored.id),
                }
            )
        self._audit_trail.record(
            AuditEvent(
                event=AuditAction.RESERVATION_REPLAYED,
                operation=Operation.RESERVATION_CREATE,
                outcome=Outcome.SUCCESS,
                resource_type=ResourceType.RESERVATION,
                resource_id=stored.id,
            )
        )
        return ReservationDetails(stored, _names(ticket_types), self._clock(), replayed=True)


def _about(event_id: uuid.UUID) -> dict[str, str | int]:
    return {"resource_type": ResourceType.EVENT.value, "resource_id": str(event_id)}


def _sellable_event(
    event: Event | None, ticket_types: Sequence[TicketType], request: ReservationRequest
) -> Event:
    """The event, if the buyer may see it and it has every requested ticket type.

    One answer for an unknown event, a draft and a foreign ticket type: a different one would tell
    a buyer that a draft exists.
    """
    known = {ticket_type.id for ticket_type in ticket_types}
    requested = {line.ticket_type_id for line in request.lines}
    if event is None or not event.visible_to_buyers or not requested <= known:
        raise UnknownTicketType(log_context=_about(request.event_id))
    return event


class GetReservation:
    """Only the owner sees a reservation; anybody else gets the answer of an unknown id (API1)."""

    def __init__(self, transactions: Transactions, audit_trail: AuditTrail, clock: Clock) -> None:
        self._transactions = transactions
        self._audit_trail = audit_trail
        self._clock = clock

    async def execute(self, buyer_id: uuid.UUID, reservation_id: uuid.UUID) -> ReservationDetails:
        async with self._transactions() as uow:
            reservation = await uow.reservations.get(reservation_id)
            owned = owned_reservation(
                reservation, buyer_id, Operation.RESERVATION_READ, self._audit_trail
            )
            ticket_types = await uow.events.ticket_types(owned.event_id)
        return ReservationDetails(owned, _names(ticket_types), self._clock())


def owned_reservation(
    reservation: Reservation | None,
    buyer_id: uuid.UUID,
    operation: Operation,
    audit_trail: AuditTrail,
) -> Reservation:
    """The reservation, if it is the caller's; otherwise the answer of an unknown id."""
    if reservation is None:
        raise NotFound()
    if reservation.buyer_id != buyer_id:
        audit_trail.record(
            AuditEvent(
                event=AuditAction.AUTHZ_DENIED,
                operation=operation,
                outcome=Outcome.FAILURE,
                level="warning",
                resource_type=ResourceType.RESERVATION,
                resource_id=reservation.id,
                reason=AuthzDenial.NOT_OWNER.value,
            )
        )
        raise NotFound()
    return reservation


class _AbandonedHold:
    """What follows the commit of an expiry or a cancellation, in Redis.

    Neither step can undo the other or the commit, so each failure is absorbed on its own. The count
    goes first: reconcile_stock repairs the units, nothing repairs a lost count (accepted, S-23).
    """

    def __init__(
        self, stock: StockCounter, abandonments: AbandonmentCounter, failure_log: FailureLog
    ) -> None:
        self._stock = stock
        self._abandonments = abandonments
        self._failure_log = failure_log

    async def settle(self, reservation: Reservation, identity_hash: str) -> None:
        try:
            await self._abandonments.record(reservation.event_id, identity_hash)
        except DependencyUnavailable as exc:
            self._failure_log.handled(exc)
        try:
            await self._stock.release(
                {item.ticket_type_id: item.quantity for item in reservation.items}
            )
        except DependencyUnavailable as exc:
            self._failure_log.handled(exc)


class CancelReservation:
    """The buyer gives a hold up, even one past its deadline that has not expired yet (F1)."""

    def __init__(
        self,
        transactions: Transactions,
        audit_trail: AuditTrail,
        stock: StockCounter,
        abandonments: AbandonmentCounter,
        failure_log: FailureLog,
    ) -> None:
        self._transactions = transactions
        self._audit_trail = audit_trail
        self._abandoned = _AbandonedHold(stock, abandonments, failure_log)

    async def execute(self, buyer: User, reservation_id: uuid.UUID) -> None:
        """Repeating it on a cancelled reservation does nothing: a client that got a 503 may have
        cancelled it already. After an unknown COMMIT nothing below runs (15-errors.md)."""
        async with audited_change(self._transactions, self._audit_trail) as (uow, change):
            # Without a lock first, so nobody can hold somebody else's row. The owner never changes.
            found = await uow.reservations.get(reservation_id)
            owned_reservation(found, buyer.id, Operation.RESERVATION_CANCEL, self._audit_trail)
            reservation = await uow.reservations.get_for_update(reservation_id)
            if reservation is None:
                raise NotFound()
            if reservation.status is ReservationStatus.CANCELLED:
                return
            reservation.cancel()
            await uow.reservations.save_status(reservation)
            for item in reservation.items:  # in ticket_type_id order
                await uow.events.release_units(item.ticket_type_id, item.quantity)
            change.stores(
                AuditEvent(
                    event=AuditAction.RESERVATION_CANCELLED,
                    operation=Operation.RESERVATION_CANCEL,
                    outcome=Outcome.SUCCESS,
                    resource_type=ResourceType.RESERVATION,
                    resource_id=reservation.id,
                )
            )
        await self._abandoned.settle(reservation, buyer.identity_hash)


class ExpireReservation:
    """Safe to run twice and to run early (F1, "Ending a hold")."""

    def __init__(
        self,
        transactions: Transactions,
        audit_trail: AuditTrail,
        stock: StockCounter,
        abandonments: AbandonmentCounter,
        tasks: TaskDispatcher,
        failure_log: FailureLog,
        clock: Clock,
    ) -> None:
        self._transactions = transactions
        self._audit_trail = audit_trail
        self._abandoned = _AbandonedHold(stock, abandonments, failure_log)
        self._tasks = tasks
        self._clock = clock

    async def execute(self, reservation_id: uuid.UUID) -> bool:
        """True when it expired the reservation, False when there was nothing to do."""
        async with audited_change(self._transactions, self._audit_trail) as (uow, change):
            reservation = await uow.reservations.get_for_update(reservation_id)
            if reservation is None or reservation.status is not ReservationStatus.HELD:
                return False
            now = self._clock()
            overdue = reservation.is_overdue(now)
            if overdue:
                reservation.expire()
                await uow.reservations.save_status(reservation)
                for item in reservation.items:  # in ticket_type_id order
                    await uow.events.release_units(item.ticket_type_id, item.quantity)
                await uow.outbox.add(reservation_expired(reservation))
                identity_hash = await uow.users.identity_hash(reservation.buyer_id)
                change.stores(
                    AuditEvent(
                        event=AuditAction.RESERVATION_EXPIRED,
                        operation=Operation.RESERVATION_EXPIRE,
                        outcome=Outcome.SUCCESS,
                        actor_type=ActorType.SYSTEM,
                        resource_type=ResourceType.RESERVATION,
                        resource_id=reservation.id,
                    )
                )
        if not overdue:
            # A hold that ends when its event starts comes here every 30 s until due (ADR 0016).
            # Outside the transaction: a slow broker must not hold the row lock. If the broker is
            # down the task itself is retried.
            await self._tasks.expire_reservation(reservation.id, delay=reservation.expires_at - now)
            return False
        # A retry would find it EXPIRED and do nothing, so a failure here is not raised.
        await self._abandoned.settle(reservation, identity_hash)
        return True
