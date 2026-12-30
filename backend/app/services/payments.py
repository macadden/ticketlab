"""Checkout and the gateway's decision (CU-07; F2 in docs/spec/04-flows.md; ADR 0019).

Checkout locks the reservation and never the payment; storing a decision locks the payment and
nothing else. That is what keeps the two, and process_payment, free of deadlocks (05-async.md).
"""

import uuid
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
from app.domain.errors import NotFound
from app.domain.ids import new_id
from app.domain.outbox import payment_refunded, reservation_confirmed
from app.domain.payments import (
    RECOVER_AFTER,
    DecisionStatus,
    Payment,
    PaymentResult,
    PaymentStatus,
    RefundReason,
    refund_reason_for,
)
from app.domain.reservations import Reservation
from app.domain.tickets import tickets_for
from app.ports.audit import AuditTrail
from app.ports.errors import DependencyUnavailable
from app.ports.failures import FailureLog
from app.ports.payments import PaymentGateway
from app.ports.persistence import Transactions, UnitOfWork
from app.ports.tasks import TaskDispatcher
from app.services.changes import Change, audited_change
from app.services.reservations import Clock, owned_reservation


@dataclass(frozen=True, slots=True)
class Checkout:
    payment_id: uuid.UUID
    redirect_url: str
    replayed: bool


class StartCheckout:
    """One PENDING payment per reservation; repeating it returns the same one (F2 step 1)."""

    def __init__(
        self,
        transactions: Transactions,
        audit_trail: AuditTrail,
        gateway: PaymentGateway,
        clock: Clock,
    ) -> None:
        self._transactions = transactions
        self._audit_trail = audit_trail
        self._gateway = gateway
        self._clock = clock

    async def execute(self, buyer_id: uuid.UUID, reservation_id: uuid.UUID) -> Checkout:
        async with audited_change(self._transactions, self._audit_trail) as (uow, change):
            # Without a lock first, so nobody can hold somebody else's row. The owner never changes.
            found = await uow.reservations.get(reservation_id)
            owned_reservation(found, buyer_id, Operation.PAYMENT_CHECKOUT, self._audit_trail)
            reservation = await uow.reservations.get_for_update(reservation_id)
            if reservation is None:
                raise NotFound()
            # The clock is read after the wait: the hold may have ended in the meantime.
            reservation.ensure_payable(self._clock())
            pending = await uow.payments.pending_of(reservation.id)
            payment = pending or Payment(
                id=new_id(),
                reservation_id=reservation.id,
                provider_ref=new_id(),
                amount_cents=reservation.total_cents,
            )
            # Before the insert: a payment that nobody can pay is never created.
            redirect_url = self._gateway.redirect_url(payment.id)
            if pending is None:
                await uow.payments.add(payment)
                change.stores(
                    AuditEvent(
                        event=AuditAction.PAYMENT_CHECKOUT_STARTED,
                        operation=Operation.PAYMENT_CHECKOUT,
                        outcome=Outcome.SUCCESS,
                        resource_type=ResourceType.PAYMENT,
                        resource_id=payment.id,
                    )
                )
        if pending is not None:
            self._audit_trail.record(
                AuditEvent(
                    event=AuditAction.PAYMENT_CHECKOUT_STARTED,
                    operation=Operation.PAYMENT_CHECKOUT,
                    outcome=Outcome.SUCCESS,
                    resource_type=ResourceType.PAYMENT,
                    resource_id=payment.id,
                    fields={"replayed": True},
                )
            )
        return Checkout(payment.id, redirect_url, replayed=pending is not None)


class ReceivePaymentDecision:
    """Store the gateway's decision before anybody tells it that it arrived (S-03).

    The first decision wins. Everything after the COMMIT may be lost: the sweep finds the payment
    by its recover_at. After an unknown COMMIT nothing is published; the gateway sends it again.
    No log line may carry the card fingerprint or the payload (S-26).
    """

    def __init__(
        self,
        transactions: Transactions,
        audit_trail: AuditTrail,
        tasks: TaskDispatcher,
        failure_log: FailureLog,
        clock: Clock,
    ) -> None:
        self._transactions = transactions
        self._audit_trail = audit_trail
        self._tasks = tasks
        self._failure_log = failure_log
        self._clock = clock

    async def execute(self, decision: PaymentResult) -> None:
        now = self._clock()
        async with audited_change(self._transactions, self._audit_trail) as (uow, change):
            stored_id = await uow.payments.store_decision(
                decision, decided_at=now, recover_at=now + RECOVER_AFTER
            )
            if stored_id is not None:
                change.stores(
                    AuditEvent(
                        event=AuditAction.PAYMENT_WEBHOOK_ACCEPTED,
                        operation=Operation.PAYMENT_RECEIVE,
                        outcome=Outcome.SUCCESS,
                        actor_type=ActorType.GATEWAY,
                        resource_type=ResourceType.PAYMENT,
                        resource_id=stored_id,
                    )
                )
            else:
                earlier = await uow.payments.by_provider_ref(decision.provider_ref)
        if stored_id is not None:
            await self._enqueue(stored_id)
        elif earlier is None:
            self._audit_trail.record(
                AuditEvent(
                    event=AuditAction.PAYMENT_UNKNOWN,
                    operation=Operation.PAYMENT_RECEIVE,
                    outcome=Outcome.FAILURE,
                    level="warning",
                    actor_type=ActorType.GATEWAY,
                    resource_type=ResourceType.PAYMENT,
                    fields={"provider_ref": str(decision.provider_ref)},
                )
            )
        elif earlier.decision != decision:
            self._audit_trail.record(
                AuditEvent(
                    event=AuditAction.PAYMENT_DECISION_CONFLICT,
                    operation=Operation.PAYMENT_RECEIVE,
                    outcome=Outcome.FAILURE,
                    level="warning",
                    actor_type=ActorType.GATEWAY,
                    resource_type=ResourceType.PAYMENT,
                    resource_id=earlier.payment_id,
                )
            )

    async def _enqueue(self, payment_id: uuid.UUID) -> None:
        try:
            await self._tasks.process_payment(payment_id)
        except DependencyUnavailable as exc:
            # The decision is stored: the sweep sends it again once recover_at has passed.
            self._failure_log.handled(exc)


# Refunds that also leave a finding of their own (S-03, S-22); a late approval is only a refund.
_FINDINGS = {
    RefundReason.AMOUNT_MISMATCH: AuditAction.PAYMENT_MISMATCH,
    RefundReason.CURRENCY_MISMATCH: AuditAction.PAYMENT_MISMATCH,
    RefundReason.LIMIT_EXCEEDED: AuditAction.PAYMENT_LIMIT_EXCEEDED,
}


class ProcessPayment:
    """Apply a stored decision, once (F2 step 5). Safe to run twice, also at the same time.

    Locks: card (advisory), payment, reservation, ticket types by id (05-async.md). Every state is
    read again under its lock. An illegal transition or units that are not held can only be a bug:
    the exception rolls everything back and the task fails.
    """

    def __init__(self, transactions: Transactions, audit_trail: AuditTrail, clock: Clock) -> None:
        self._transactions = transactions
        self._audit_trail = audit_trail
        self._clock = clock

    async def execute(self, payment_id: uuid.UUID) -> bool:
        """True when it applied the decision, False when there was nothing to do."""
        async with audited_change(self._transactions, self._audit_trail) as (uow, change):
            found = await uow.payments.unapplied(payment_id)
            if found is None:
                return False
            decision = found.decision
            await uow.payments.lock_card(found.event_id, decision.payment_fingerprint)
            payment = await uow.payments.get_for_update(payment_id)
            if payment is None or payment.status is not PaymentStatus.PENDING:
                return False
            reservation = await uow.reservations.get_for_update(payment.reservation_id)
            if reservation is None:
                raise RuntimeError(f"payment {payment.id} has no reservation")
            now = self._clock()  # after the wait: the hold may have ended in the meantime
            if decision.status is DecisionStatus.REJECTED:
                # The reservation stays HELD: the buyer may check out again until it expires.
                payment.reject()
                await uow.payments.save_outcome(payment)
                change.stores(_applied(AuditAction.PAYMENT_REJECTED, Outcome.SUCCESS, payment))
                return True
            reason = refund_reason_for(
                payment,
                decision,
                reservation,
                card_units=await uow.payments.units_of_card(
                    reservation.event_id, decision.payment_fingerprint
                ),
                now=now,
            )
            if reason is None:
                await self._confirm(uow, change, payment, reservation, now)
            else:
                await self._refund(uow, change, payment, reservation, reason)
        return True

    async def _confirm(
        self,
        uow: UnitOfWork,
        change: Change,
        payment: Payment,
        reservation: Reservation,
        now: datetime,
    ) -> None:
        payment.approve()
        reservation.confirm()
        await uow.payments.save_outcome(payment)
        await uow.reservations.save_status(reservation)
        for item in reservation.items:  # in ticket_type_id order
            await uow.events.sell_units(item.ticket_type_id, item.quantity)
        tickets = tickets_for(reservation, now)
        await uow.tickets.add_all(tickets)
        await uow.outbox.add(reservation_confirmed(reservation, tickets))
        # Redis is not touched: its units left the counter when they were reserved.
        change.stores(
            _applied(AuditAction.PAYMENT_APPROVED, Outcome.SUCCESS, payment),
            AuditEvent(
                event=AuditAction.RESERVATION_CONFIRMED,
                operation=Operation.PAYMENT_PROCESS,
                outcome=Outcome.SUCCESS,
                actor_type=ActorType.GATEWAY,
                resource_type=ResourceType.RESERVATION,
                resource_id=reservation.id,
            ),
        )

    async def _refund(
        self,
        uow: UnitOfWork,
        change: Change,
        payment: Payment,
        reservation: Reservation,
        reason: RefundReason,
    ) -> None:
        payment.refund(reason)
        await uow.payments.save_outcome(payment)
        await uow.outbox.add(payment_refunded(payment, reservation))
        finding = _FINDINGS.get(reason)
        if finding is None:
            change.stores(_applied(AuditAction.PAYMENT_REFUNDED, Outcome.SUCCESS, payment))
        else:
            change.stores(
                _applied(finding, Outcome.FAILURE, payment),
                _applied(AuditAction.PAYMENT_REFUNDED, Outcome.SUCCESS, payment),
            )


def _applied(event: AuditAction, outcome: Outcome, payment: Payment) -> AuditEvent:
    return AuditEvent(
        event=event,
        operation=Operation.PAYMENT_PROCESS,
        outcome=outcome,
        level="warning" if outcome is Outcome.FAILURE else "info",
        actor_type=ActorType.GATEWAY,
        resource_type=ResourceType.PAYMENT,
        resource_id=payment.id,
        reason=payment.refund_reason,
    )
