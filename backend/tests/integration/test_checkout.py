"""Checkout over real PostgreSQL (CU-07; F2 step 1 in 04-flows.md; ADR 0019)."""

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select, text, update

from app.adapters.fake_payment_gateway import FakePaymentGateway
from app.domain.audit import AuditAction, AuditEvent, Operation, Outcome, ResourceType
from app.domain.errors import InvalidReservationTransition, NotFound, ReservationExpired
from app.domain.ids import new_id
from app.domain.payments import CURRENCY, DecisionStatus
from app.domain.reservations import Reservation, ReservationStatus
from app.domain.users import User
from app.infrastructure.db.models import PaymentRow, ReservationRow, TicketTypeRow
from app.infrastructure.db.unit_of_work import SqlTransactions
from app.ports.errors import DependencyUnavailable
from tests.integration.box_office import PRICE, BoxOffice, now, open_box_office
from tests.integration.conftest import Stack


@pytest.fixture
async def office(migrated_stack: Stack) -> AsyncIterator[BoxOffice]:
    async with open_box_office(migrated_stack.settings) as opened:
        yield opened


async def _hold(office: BoxOffice) -> tuple[User, Reservation]:
    event_id, [ticket] = await office.event(10)
    buyer = await office.buyer()
    return buyer, (await office.reserve(buyer, event_id, {ticket: 2})).reservation


def _started(payment_id: uuid.UUID, **fields: Any) -> AuditEvent:
    return AuditEvent(
        event=AuditAction.PAYMENT_CHECKOUT_STARTED,
        operation=Operation.PAYMENT_CHECKOUT,
        outcome=Outcome.SUCCESS,
        resource_type=ResourceType.PAYMENT,
        resource_id=payment_id,
        fields=fields,
    )


async def _set_payment(office: BoxOffice, payment_id: uuid.UUID, **values: Any) -> None:
    async with office.engine.begin() as db:
        await db.execute(update(PaymentRow).where(PaymentRow.id == payment_id).values(**values))


async def test_a_checkout_and_its_repeat(office: BoxOffice) -> None:
    buyer, held = await _hold(office)
    office.audit.events.clear()
    office.tasks.dispatched.clear()
    first = await office.checkout(buyer, held.id)
    again = await office.checkout(buyer, held.id)
    assert (first.replayed, again.replayed) == (False, True)
    assert first.payment_id == again.payment_id
    assert first.redirect_url == again.redirect_url == f"/fake-gateway/{first.payment_id}"
    row = await office.payment(first.payment_id)
    assert (row.reservation_id, row.status) == (held.id, "PENDING")
    assert (row.amount_cents, row.currency) == (2 * PRICE, CURRENCY)
    assert row.provider_ref not in {row.id, held.id}
    assert (row.raw_payload, row.decided_at, row.recover_at) == (None, None, None)
    assert await office.payments_of(held.id) == 1
    assert office.audit.events == [
        _started(first.payment_id),
        _started(first.payment_id, replayed=True),
    ]
    assert office.tasks.dispatched == []  # there is nothing to process yet


async def test_only_the_owner_can_check_out(office: BoxOffice) -> None:
    _, held = await _hold(office)
    stranger = await office.buyer()
    office.audit.events.clear()
    with pytest.raises(NotFound):
        await office.checkout(stranger, held.id)
    [denied] = office.audit.events
    assert (denied.event, denied.operation) == (
        AuditAction.AUTHZ_DENIED,
        Operation.PAYMENT_CHECKOUT,
    )
    with pytest.raises(NotFound):
        await office.checkout(stranger, new_id())
    assert await office.payments_of(held.id) == 0


@pytest.mark.parametrize("status", ["CONFIRMED", "EXPIRED", "CANCELLED"])
async def test_a_reservation_that_ended_cannot_be_paid(office: BoxOffice, status: str) -> None:
    buyer, held = await _hold(office)
    async with office.engine.begin() as db:
        ended = update(ReservationRow).where(ReservationRow.id == held.id)
        await db.execute(ended.values(status=status))
    with pytest.raises(InvalidReservationTransition) as refused:
        await office.checkout(buyer, held.id)
    assert refused.value.log_context["action"] == Operation.PAYMENT_CHECKOUT.value
    assert await office.payments_of(held.id) == 0


async def test_a_hold_can_be_paid_until_its_last_moment(office: BoxOffice) -> None:
    buyer, held = await _hold(office)
    office.clock = lambda: held.expires_at
    with pytest.raises(ReservationExpired):
        await office.checkout(buyer, held.id)
    assert await office.payments_of(held.id) == 0
    office.clock = lambda: held.expires_at - timedelta(microseconds=1)
    assert not (await office.checkout(buyer, held.id)).replayed


async def test_without_a_gateway_nothing_is_created(office: BoxOffice) -> None:
    buyer, held = await _hold(office)
    working, office.gateway = office.gateway, FakePaymentGateway(enabled=False)
    office.audit.events.clear()
    with pytest.raises(DependencyUnavailable) as refused:
        await office.checkout(buyer, held.id)
    assert refused.value.log_context == {"dependency": "payment_gateway"}
    assert await office.payments_of(held.id) == 0
    assert office.audit.events == []

    office.gateway = working
    existing = await office.checkout(buyer, held.id)
    before = await office.payment(existing.payment_id)
    office.gateway = FakePaymentGateway(enabled=False)
    office.audit.events.clear()
    with pytest.raises(DependencyUnavailable):
        await office.checkout(buyer, held.id)
    assert await office.payment(existing.payment_id) == before
    assert await office.payments_of(held.id) == 1
    assert office.audit.events == []


async def test_a_buyer_can_pay_again_after_a_rejection(office: BoxOffice) -> None:
    buyer, held = await _hold(office)
    first = await office.checkout(buyer, held.id)
    await office.decide(await office.approval(first.payment_id, status=DecisionStatus.REJECTED))
    await _set_payment(office, first.payment_id, status="REJECTED")
    second = await office.checkout(buyer, held.id)
    assert not second.replayed
    assert second.payment_id != first.payment_id
    assert await office.payments_of(held.id) == 2


# --- Races ----------------------------------------------------------------------------------------


async def test_two_checkouts_at_once_create_one_payment(office: BoxOffice) -> None:
    buyer, held = await _hold(office)
    async with office.engine.connect() as holder:
        # Reads and row locks pass and inserts wait, so both versions of the code stop here.
        await holder.execute(text("LOCK TABLE payments IN SHARE MODE"))
        one = asyncio.create_task(office.checkout(buyer, held.id))
        await office.wait_until_all_block([one])
        two = asyncio.create_task(office.checkout(buyer, held.id))
        blocked = await office.wait_until_all_block([one, two])
        await holder.rollback()
        first, second = await asyncio.gather(one, two, return_exceptions=True)
    assert not isinstance(first, BaseException), repr(first)
    assert not isinstance(second, BaseException), repr(second)
    assert (first.replayed, second.replayed) == (False, True)
    assert first.payment_id == second.payment_id
    assert await office.payments_of(held.id) == 1
    # Where each one waited: the first with the reservation locked, the second for that lock.
    assert blocked[0].startswith("INSERT INTO payments")
    assert "FROM reservations" in blocked[1]
    assert blocked[1].endswith("FOR UPDATE")


async def test_a_checkout_during_an_expiry_waits_and_is_refused(office: BoxOffice) -> None:
    buyer, held = await _hold(office)
    [item] = held.items
    async with office.engine.connect() as holder:
        # The expiry stops with the reservation row locked, before it can commit.
        await holder.execute(
            select(TicketTypeRow.id)
            .where(TicketTypeRow.id == item.ticket_type_id)
            .with_for_update()
        )
        office.clock = lambda: held.expires_at
        expiring = asyncio.create_task(office.expire(held.id))
        await office.wait_until_all_block([expiring])
        # By its own clock the hold still runs: only the state read under the lock can refuse it.
        office.clock = now
        paying = asyncio.create_task(office.checkout(buyer, held.id))
        blocked = await office.wait_until_all_block([expiring, paying])
        await holder.rollback()
        expired, refused = await asyncio.gather(expiring, paying, return_exceptions=True)
    assert expired is True
    assert isinstance(refused, InvalidReservationTransition), repr(refused)
    assert await office.payments_of(held.id) == 0
    assert await office.statuses(buyer) == [ReservationStatus.EXPIRED]
    assert blocked[1].endswith("FOR UPDATE")


async def test_the_read_under_the_lock_never_returns_an_older_row(office: BoxOffice) -> None:
    # SQLAlchemy keeps the first version of a row for as long as something refers to it. Today
    # nothing does, so the test above passes by itself; here `kept` does, as a new caller could.
    _, held = await _hold(office)
    row = select(ReservationRow).where(ReservationRow.id == held.id)
    async with office.infrastructure.resources.sessions() as session:
        async with SqlTransactions(session)() as uow:
            kept = (await session.scalars(row)).one()
            async with office.engine.begin() as other:
                ended = update(ReservationRow).where(ReservationRow.id == held.id)
                await other.execute(ended.values(status="EXPIRED"))
            assert kept.status == "HELD"
            locked = await uow.reservations.get_for_update(held.id)
    assert locked is not None
    assert locked.status is ReservationStatus.EXPIRED


async def test_a_hold_that_ends_while_the_checkout_waits_is_refused(office: BoxOffice) -> None:
    buyer, held = await _hold(office)
    moment = held.expires_at - timedelta(seconds=1)
    office.clock = lambda: moment
    async with office.engine.connect() as holder:
        await holder.execute(
            select(ReservationRow.id).where(ReservationRow.id == held.id).with_for_update()
        )
        paying = asyncio.create_task(office.checkout(buyer, held.id))
        await office.wait_until_all_block([paying])
        moment = held.expires_at
        await holder.rollback()
        [refused] = await asyncio.gather(paying, return_exceptions=True)
    assert isinstance(refused, ReservationExpired), repr(refused)
    assert await office.payments_of(held.id) == 0


@pytest.mark.parametrize("decision", list(DecisionStatus))
async def test_a_checkout_never_waits_for_a_payment_being_processed(
    office: BoxOffice, decision: DecisionStatus
) -> None:
    buyer, held = await _hold(office)
    first = await office.checkout(buyer, held.id)
    await office.decide(await office.approval(first.payment_id, status=decision))
    async with office.engine.connect() as processing:
        applied = update(PaymentRow).where(PaymentRow.id == first.payment_id)
        await processing.execute(applied.values(status=decision.value.upper()))
        pid = await processing.scalar(text("SELECT pg_backend_pid()"))
        again = await office.without_waiting(office.checkout(buyer, held.id))
        async with office.engine.connect() as db:
            query = text("SELECT state FROM pg_stat_activity WHERE pid = :pid")
            # Its UPDATE is still uncommitted when the answer arrives.
            assert await db.scalar(query, {"pid": pid}) == "idle in transaction"
        await processing.rollback()
    assert (again.payment_id, again.replayed) == (first.payment_id, True)
    assert await office.payments_of(held.id) == 1
