"""Applying a stored decision over real PostgreSQL (F2 step 5; S-03, S-16, S-22)."""

import asyncio
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import func, select, text, update

from app.domain.audit import (
    ActorType,
    AuditAction,
    AuditEvent,
    Operation,
    Outcome,
    ResourceType,
)
from app.domain.errors import InvalidReservationTransition
from app.domain.ids import new_id
from app.domain.payments import DecisionStatus, PaymentStatus
from app.domain.reservations import Reservation
from app.domain.users import User
from app.infrastructure.db.models import PaymentRow, ReservationRow, TicketTypeRow
from app.infrastructure.db.unit_of_work import SqlTransactions
from app.ports.errors import CommitOutcomeUnknown
from app.services import payments as payment_services
from tests.integration.box_office import CARD, Books, BoxOffice, now, open_box_office
from tests.integration.conftest import Stack
from tests.integration.lossy_proxy import lossy_proxy

REJECTED = {"status": DecisionStatus.REJECTED}
OTHER_CARD = "e2" * 32


@pytest.fixture
async def office(migrated_stack: Stack) -> AsyncIterator[BoxOffice]:
    async with open_box_office(migrated_stack.settings) as opened:
        yield opened


@dataclass(frozen=True)
class Order:
    buyer: User
    held: Reservation
    payment_id: uuid.UUID


async def _order(
    office: BoxOffice, event_id: uuid.UUID, units: dict[uuid.UUID, int], **decision: Any
) -> Order:
    """A hold whose payment has a stored decision: an approval, with these changes."""
    buyer = await office.buyer()
    held = (await office.reserve(buyer, event_id, units)).reservation
    payment_id = (await office.checkout(buyer, held.id)).payment_id
    await office.decide(await office.approval(payment_id, **decision))
    office.audit.events.clear()
    office.tasks.dispatched.clear()
    return Order(buyer, held, payment_id)


async def _simple_order(office: BoxOffice, **decision: Any) -> Order:
    event_id, [ticket] = await office.event(10)
    return await _order(office, event_id, {ticket: 2}, **decision)


def _of_payment(action: AuditAction, order: Order, reason: str | None = None) -> AuditEvent:
    finding = action in {AuditAction.PAYMENT_MISMATCH, AuditAction.PAYMENT_LIMIT_EXCEEDED}
    return AuditEvent(
        event=action,
        operation=Operation.PAYMENT_PROCESS,
        outcome=Outcome.FAILURE if finding else Outcome.SUCCESS,
        level="warning" if finding else "info",
        actor_type=ActorType.GATEWAY,
        resource_type=ResourceType.PAYMENT,
        resource_id=order.payment_id,
        reason=reason,
    )


def _confirmed(order: Order) -> list[AuditEvent]:
    approved = _of_payment(AuditAction.PAYMENT_APPROVED, order)
    return [
        approved,
        replace(
            approved,
            event=AuditAction.RESERVATION_CONFIRMED,
            resource_type=ResourceType.RESERVATION,
            resource_id=order.held.id,
        ),
    ]


def _unknown(order: Order) -> AuditEvent:
    return replace(
        _of_payment(AuditAction.COMMIT_OUTCOME_UNKNOWN, order),
        outcome=Outcome.UNKNOWN,
        level="warning",
    )


def _refunded(
    reason: str, *, reservation: str = "HELD", held: int = 2, before: tuple[str, ...] = ()
) -> Books:
    """A refund touches the payment and nothing else."""
    return Books(
        payments=(("REFUNDED", reason),),
        reservation=reservation,
        units=((held, 0),),
        tickets=0,
        outbox=(*before, "PaymentRefunded"),
    )


SOLD = Books(
    payments=(("APPROVED", None),),
    reservation="CONFIRMED",
    units=((0, 2),),
    tickets=2,
    outbox=("ReservationConfirmed",),
)


# --- Every outcome --------------------------------------------------------------------------------


async def test_an_approval_confirms_the_reservation_once(office: BoxOffice) -> None:
    event_id, [first, second] = await office.event(10, 10)
    order = await _order(office, event_id, {first: 2, second: 1})
    moment = now()
    office.clock = lambda: moment
    assert await office.process(order.payment_id) is True
    books = await office.books(order.held.id)
    assert books == Books(
        payments=(("APPROVED", None),),
        reservation="CONFIRMED",
        units=((0, 2), (0, 1)),
        tickets=3,
        outbox=("ReservationConfirmed",),
    )
    tickets = await office.tickets_of(order.held.id)
    assert [ticket.ticket_type_id for ticket in tickets] == [first, first, second]
    assert len({ticket.jti for ticket in tickets}) == 3
    for ticket in tickets:
        assert (ticket.status, ticket.holder_id) == ("PENDING_PDF", order.buyer.id)
        assert ticket.recover_at == moment + timedelta(seconds=60)  # the sweep will find it
    [event] = await office.expired_events(order.held.id)
    assert sorted(event.payload["ticket_ids"]) == sorted(str(ticket.id) for ticket in tickets)
    assert event.payload["buyer_id"] == str(order.buyer.id)
    assert office.audit.events == _confirmed(order)
    # The units left the Redis counter when they were reserved, and the PDF task has no worker yet.
    assert [await office.counter(first), await office.counter(second)] == [8, 9]
    assert office.tasks.dispatched == []

    assert await office.process(order.payment_id) is False
    assert await office.books(order.held.id) == books
    assert await office.tickets_of(order.held.id) == tickets
    assert office.audit.events == _confirmed(order)


async def test_a_rejection_leaves_the_hold_and_the_buyer_can_pay_again(office: BoxOffice) -> None:
    order = await _simple_order(office, **REJECTED)
    assert await office.process(order.payment_id) is True
    assert await office.books(order.held.id) == Books(
        payments=(("REJECTED", None),), reservation="HELD", units=((2, 0),), tickets=0, outbox=()
    )
    assert office.audit.events == [_of_payment(AuditAction.PAYMENT_REJECTED, order)]
    again = await office.checkout(order.buyer, order.held.id)
    await office.decide(await office.approval(again.payment_id))
    assert await office.process(again.payment_id) is True
    paid = (("REJECTED", None), ("APPROVED", None))
    assert await office.books(order.held.id) == replace(SOLD, payments=paid)


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"amount_cents": 2999}, "amount_mismatch"),
        ({"amount_cents": 3001}, "amount_mismatch"),
        ({"currency": "USD"}, "currency_mismatch"),
    ],
)
async def test_s03_a_mismatch_is_refunded(
    office: BoxOffice, change: dict[str, Any], reason: str
) -> None:
    order = await _simple_order(office, **change)
    assert await office.process(order.payment_id) is True
    assert await office.books(order.held.id) == _refunded(reason)
    [event] = await office.expired_events(order.held.id)
    assert event.payload == {
        "payment_id": str(order.payment_id),
        "reservation_id": str(order.held.id),
        "buyer_id": str(order.buyer.id),
    }
    assert office.audit.events == [
        _of_payment(AuditAction.PAYMENT_MISMATCH, order, reason),
        _of_payment(AuditAction.PAYMENT_REFUNDED, order, reason),
    ]


@pytest.mark.parametrize("state", ["overdue", "expired", "cancelled"])
async def test_a_late_approval_is_refunded(office: BoxOffice, state: str) -> None:
    order = await _simple_order(office)
    if state == "cancelled":
        await office.cancel(order.buyer, order.held.id)
        expected = _refunded("reservation_not_held", reservation="CANCELLED", held=0)
    else:
        office.clock = lambda: order.held.expires_at
        expected = _refunded("reservation_expired")
        if state == "expired":
            assert await office.expire(order.held.id)
            before = ("ReservationExpired",)
            expected = _refunded(
                "reservation_not_held", reservation="EXPIRED", held=0, before=before
            )
    office.audit.events.clear()
    assert await office.process(order.payment_id) is True
    assert await office.books(order.held.id) == expected
    [(_, reason)] = expected.payments
    assert office.audit.events == [_of_payment(AuditAction.PAYMENT_REFUNDED, order, reason)]


async def test_a_hold_is_confirmed_until_its_last_moment(office: BoxOffice) -> None:
    order = await _simple_order(office)
    office.clock = lambda: order.held.expires_at - timedelta(microseconds=1)
    assert await office.process(order.payment_id) is True
    assert await office.books(order.held.id) == SOLD


async def test_nothing_to_apply_is_a_noop(office: BoxOffice) -> None:
    event_id, [ticket] = await office.event(10)
    buyer = await office.buyer()
    held = (await office.reserve(buyer, event_id, {ticket: 2})).reservation
    undecided = (await office.checkout(buyer, held.id)).payment_id
    office.audit.events.clear()
    before = await office.payment(undecided)
    assert await office.process(undecided) is False
    assert await office.process(new_id()) is False
    assert await office.payment(undecided) == before
    assert office.audit.events == []


# --- The limit per card (S-22) --------------------------------------------------------------------


@pytest.mark.parametrize(("second", "confirmed"), [(2, True), (3, False)])
async def test_s22_a_card_buys_six_units_of_an_event_and_not_seven(
    office: BoxOffice, second: int, confirmed: bool
) -> None:
    event_id, [ticket] = await office.event(20)
    first = await _order(office, event_id, {ticket: 4})
    assert await office.process(first.payment_id)
    order = await _order(office, event_id, {ticket: second})
    assert await office.process(order.payment_id) is True
    books = await office.books(order.held.id)
    if confirmed:
        assert books == replace(SOLD, units=((0, 6),))
        assert office.audit.events == _confirmed(order)
    else:
        assert books == replace(_refunded("limit_exceeded"), units=((3, 4),))
        assert office.audit.events == [
            _of_payment(AuditAction.PAYMENT_LIMIT_EXCEEDED, order, "limit_exceeded"),
            _of_payment(AuditAction.PAYMENT_REFUNDED, order, "limit_exceeded"),
        ]


@pytest.mark.parametrize("other", ["event", "card", "refunded", "rejected", "not applied"])
async def test_s22_only_confirmed_units_of_the_same_card_and_event_count(
    office: BoxOffice, other: str
) -> None:
    event_id, [ticket] = await office.event(20)
    changes: dict[str, Any] = {"payment_fingerprint": OTHER_CARD} if other == "card" else {}
    if other == "refunded":
        changes = {"amount_cents": 1}
    if other == "rejected":
        changes = REJECTED
    first_event, first_ticket = event_id, ticket
    if other == "event":
        first_event, [first_ticket] = await office.event(20)
    first = await _order(office, first_event, {first_ticket: 4}, **changes)
    if other != "not applied":
        assert await office.process(first.payment_id)
    if other == "rejected":  # and then the same reservation is paid with another card
        again = (await office.checkout(first.buyer, first.held.id)).payment_id
        await office.decide(await office.approval(again, payment_fingerprint=OTHER_CARD))
        assert await office.process(again)
        assert (await office.books(first.held.id)).reservation == "CONFIRMED"
    order = await _order(office, event_id, {ticket: 4})
    assert await office.process(order.payment_id) is True
    assert (await office.books(order.held.id)).reservation == "CONFIRMED"


# --- Bugs: never a success, never a noop, nothing stored ------------------------------------------


async def test_units_that_are_not_held_roll_everything_back(office: BoxOffice) -> None:
    event_id, [first, second] = await office.event(10, 10)
    order = await _order(office, event_id, {first: 2, second: 2})
    async with office.engine.begin() as db:
        drift = update(TicketTypeRow).where(TicketTypeRow.id == second)
        await db.execute(drift.values(held=1))
    before = await office.books(order.held.id)
    with pytest.raises(RuntimeError, match="does not hold 2 units"):
        await office.process(order.payment_id)
    # The first type had already been sold in the same transaction.
    assert await office.books(order.held.id) == before
    assert before.units == ((2, 0), (1, 0))
    assert office.audit.events == []


async def test_an_illegal_transition_rolls_everything_back(
    office: BoxOffice, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Unreachable today. If the rule above it ever lets one through, the entity still refuses it;
    # test_task_logging.py shows that the task then fails.
    order = await _simple_order(office)
    await office.cancel(order.buyer, order.held.id)
    office.audit.events.clear()
    before = await office.books(order.held.id)
    monkeypatch.setattr(payment_services, "refund_reason_for", lambda *_, **__: None)
    with pytest.raises(InvalidReservationTransition):
        await office.process(order.payment_id)
    assert await office.books(order.held.id) == before
    assert before.payments == (("PENDING", None),)
    assert office.audit.events == []


# --- Races ----------------------------------------------------------------------------------------


async def _race(
    office: BoxOffice, hold: Any, first: Any, second: Any, *, second_clock: Any = now
) -> tuple[list[str], list[Any]]:
    """Both seen waiting, the first one first, while another session holds what `hold` locks."""
    async with office.engine.connect() as holder:
        await holder.execute(hold)
        one = asyncio.create_task(first())
        await office.wait_until_all_block([one])
        office.clock = second_clock
        two = asyncio.create_task(second())
        blocked = await office.wait_until_all_block([one, two])
        await holder.rollback()
        return blocked, await asyncio.gather(one, two, return_exceptions=True)


def _row_of(order: Order) -> Any:
    [item] = order.held.items
    return select(TicketTypeRow.id).where(TicketTypeRow.id == item.ticket_type_id).with_for_update()


async def test_two_runs_of_one_payment_sell_it_once(office: BoxOffice) -> None:
    """Two messages, or one delivered twice: after a RabbitMQ memory alarm of about 3 minutes the
    broker closes the worker's connection and redelivers the message while its first run is still
    going (05-async.md).
    """
    order = await _simple_order(office)

    async def run() -> bool:
        return await office.process(order.payment_id)

    blocked, results = await _race(office, _row_of(order), run, run)
    assert results == [True, False]
    assert await office.books(order.held.id) == SOLD
    assert office.audit.events == _confirmed(order)
    assert blocked[0].startswith("UPDATE ticket_types")
    assert "pg_advisory_xact_lock" in blocked[1]


async def test_s22_one_card_cannot_pass_its_limit_with_two_payments_at_once(
    office: BoxOffice,
) -> None:
    # Different buyers and different ticket types: no row lock can make the second one wait.
    event_id, types = await office.event(10, 10)
    orders = [await _order(office, event_id, {ticket: 4}) for ticket in types]
    office.audit.events.clear()
    # Reads and row locks pass and inserts wait, so both versions of the code stop here.
    blocked, results = await _race(
        office,
        text("LOCK TABLE tickets IN SHARE MODE"),
        lambda: office.process(orders[0].payment_id),
        lambda: office.process(orders[1].payment_id),
    )
    assert results == [True, True]
    assert [await office.books(order.held.id) for order in orders] == [
        replace(SOLD, units=((0, 4),), tickets=4),
        _refunded("limit_exceeded", held=4),
    ]
    assert blocked[0].startswith("INSERT INTO tickets")
    assert "pg_advisory_xact_lock" in blocked[1]


async def _ending(office: BoxOffice, order: Order, how: str) -> Any:
    if how == "expiry":
        return await office.expire(order.held.id)
    return await office.cancel(order.buyer, order.held.id)


async def _order_among_others(office: BoxOffice) -> Order:
    """Somebody else holds units of the same type: code without its lock can take those."""
    event_id, [ticket] = await office.event(10)
    await office.reserve(await office.buyer(), event_id, {ticket: 5})
    return await _order(office, event_id, {ticket: 2})


@pytest.mark.parametrize("how", ["expiry", "cancellation"])
async def test_an_approval_that_waits_for_the_end_of_its_hold_is_refunded(
    office: BoxOffice, how: str
) -> None:
    order = await _order_among_others(office)
    office.clock = lambda: order.held.expires_at
    # By the clock of the payment the hold still runs: only the state under the lock refuses it.
    blocked, results = await _race(
        office,
        _row_of(order),
        lambda: _ending(office, order, how),
        lambda: office.process(order.payment_id),
    )
    expired = how == "expiry"
    assert results == [True if expired else None, True]
    assert await office.books(order.held.id) == _refunded(
        "reservation_not_held",
        reservation="EXPIRED" if expired else "CANCELLED",
        held=5,
        before=("ReservationExpired",) if expired else (),
    )
    assert blocked[0].startswith("UPDATE ticket_types")
    assert "FROM reservations" in blocked[1]
    assert blocked[1].endswith("FOR UPDATE")


@pytest.mark.parametrize("how", ["expiry", "cancellation"])
async def test_a_hold_that_is_being_paid_does_not_end(office: BoxOffice, how: str) -> None:
    order = await _order_among_others(office)
    blocked, results = await _race(
        office,
        _row_of(order),
        lambda: office.process(order.payment_id),
        lambda: _ending(office, order, how),
        second_clock=lambda: order.held.expires_at,
    )
    assert results[0] is True
    if how == "expiry":
        assert results[1] is False
    else:
        assert isinstance(results[1], InvalidReservationTransition), repr(results[1])
    assert await office.books(order.held.id) == replace(SOLD, units=((5, 2),))
    [item] = order.held.items
    assert await office.counter(item.ticket_type_id) == 3  # nothing was given back
    assert blocked[0].startswith("UPDATE ticket_types")
    assert "FROM reservations" in blocked[1]
    assert blocked[1].endswith("FOR UPDATE")


@pytest.mark.parametrize("decision", list(DecisionStatus))
async def test_a_checkout_during_a_decision_sees_its_result(
    office: BoxOffice, decision: DecisionStatus
) -> None:
    order = await _simple_order(office, status=decision)
    blocked, [applied, checkout] = await _race(
        office,
        # Row locks pass and writes wait: the run stops with the payment and the reservation locked.
        text("LOCK TABLE payments IN SHARE MODE"),
        lambda: office.process(order.payment_id),
        lambda: office.checkout(order.buyer, order.held.id),
    )
    assert applied is True
    if decision is DecisionStatus.APPROVED:
        assert isinstance(checkout, InvalidReservationTransition), repr(checkout)
        assert await office.books(order.held.id) == SOLD
    else:
        # Never the payment that has just been rejected: nobody could approve it any more.
        assert not isinstance(checkout, BaseException), repr(checkout)
        assert (checkout.payment_id != order.payment_id, checkout.replayed) == (True, False)
        books = await office.books(order.held.id)
        assert books.payments == (("REJECTED", None), ("PENDING", None))
    assert blocked[0].startswith("UPDATE payments")
    assert "FROM reservations" in blocked[1]
    assert blocked[1].endswith("FOR UPDATE")


async def test_a_hold_that_ends_while_the_payment_waits_is_refunded(office: BoxOffice) -> None:
    order = await _simple_order(office)
    moment = order.held.expires_at - timedelta(seconds=1)
    office.clock = lambda: moment
    async with office.engine.connect() as holder:
        await holder.execute(
            select(ReservationRow.id).where(ReservationRow.id == order.held.id).with_for_update()
        )
        paying = asyncio.create_task(office.process(order.payment_id))
        await office.wait_until_all_block([paying])
        moment = order.held.expires_at
        await holder.rollback()
        assert await paying is True
    assert await office.books(order.held.id) == _refunded("reservation_expired")


async def test_the_payment_read_under_its_lock_is_never_an_older_row(office: BoxOffice) -> None:
    # As in test_checkout.py: `kept` stands for a caller that still refers to the row.
    order = await _simple_order(office)
    row = select(PaymentRow).where(PaymentRow.id == order.payment_id)
    async with office.infrastructure.resources.sessions() as session:
        async with SqlTransactions(session)() as uow:
            kept = (await session.scalars(row)).one()
            assert await office.process(order.payment_id)
            assert kept.status == "PENDING"
            locked = await uow.payments.get_for_update(order.payment_id)
    assert locked is not None
    assert locked.status is PaymentStatus.APPROVED


async def _waits_for(office: BoxOffice, run: asyncio.Task[Any], pid: int, freed: list[int]) -> str:
    """The statement that waits for a lock of the session `pid`; another blocker fails at once."""
    query = text(
        "SELECT query, pg_blocking_pids(pid) AS blockers FROM pg_stat_activity"
        " WHERE wait_event_type = 'Lock'"
    )
    async with asyncio.timeout(10):
        while True:
            assert not run.done(), f"it did not wait: {run}"
            async with office.engine.connect() as db:
                waiting = (await db.execute(query)).one_or_none()
            if waiting is not None and not set(waiting.blockers) & set(freed):
                assert waiting.blockers in ([], [pid]), waiting
                if waiting.blockers:
                    return str(waiting.query)
            await asyncio.sleep(0.02)


async def test_the_locks_are_taken_in_the_order_of_the_spec(
    office: BoxOffice, migrated_stack: Stack
) -> None:
    """Card, payment, reservation, ticket types by id (05-async.md).

    One session holds each lock. They let go one by one, and every time the run must be waiting for
    exactly the next one.
    """
    event_id, types = await office.event(10, 10)
    order = await _order(office, event_id, {types[1]: 1, types[0]: 1})
    card = func.hashtextextended(f"{event_id}:{CARD}", 0)

    def row(table: Any, key: uuid.UUID) -> Any:
        return select(table.id).where(table.id == key).with_for_update()

    locks = [
        ("SELECT pg_advisory_xact_lock", select(func.pg_advisory_xact_lock(card))),
        ("SELECT payments.", row(PaymentRow, order.payment_id)),
        ("SELECT reservations.", row(ReservationRow, order.held.id)),
        ("UPDATE ticket_types", row(TicketTypeRow, types[0])),
        ("UPDATE ticket_types", row(TicketTypeRow, types[1])),
    ]
    async with (
        open_box_office(migrated_stack.settings) as more,  # one pool is too small for all of them
        office.engine.connect() as a,
        office.engine.connect() as b,
        more.engine.connect() as c,
        more.engine.connect() as d,
        more.engine.connect() as e,
    ):
        holders = [a, b, c, d, e]
        for holder, (_, lock) in zip(holders, locks, strict=True):
            await holder.execute(lock)
        pids = [await holder.scalar(text("SELECT pg_backend_pid()")) for holder in holders]
        run = asyncio.create_task(office.process(order.payment_id))
        for number, (holder, (statement, _)) in enumerate(zip(holders, locks, strict=True)):
            waiting = await _waits_for(office, run, pids[number], pids[:number])
            assert waiting.startswith(statement)
            await holder.rollback()
        assert await run is True


# --- An unknown COMMIT and its retry --------------------------------------------------------------


@pytest.mark.logging
@pytest.mark.parametrize("delivered", [True, False], ids=["stored", "not_stored"])
@pytest.mark.parametrize("outcome", ["approved", "rejected", "mismatch", "limit", "late"])
async def test_an_unknown_commit_keeps_the_finding_and_its_retry_applies_it_once(
    migrated_stack: Stack, outcome: str, delivered: bool
) -> None:
    settings = migrated_stack.settings
    changes: dict[str, dict[str, Any]] = {"rejected": REJECTED, "mismatch": {"amount_cents": 1}}
    async with (
        lossy_proxy(settings.db_host, settings.db_port) as proxy,
        open_box_office(settings, db_host="127.0.0.1", db_port=proxy.port) as office,
        open_box_office(settings) as seed,
    ):
        event_id, types = await seed.event(10, 10)
        if outcome == "limit":
            earlier = await _order(seed, event_id, {types[1]: 5})
            assert await seed.process(earlier.payment_id)
        order = await _order(seed, event_id, {types[0]: 2}, **changes.get(outcome, {}))
        if outcome == "late":
            office.clock = lambda: order.held.expires_at
        before = await seed.books(order.held.id)

        refunded = AuditAction.PAYMENT_REFUNDED
        findings: list[AuditEvent] = []
        match outcome:
            case "approved":
                expected, successes = SOLD, _confirmed(order)
            case "rejected":
                expected = replace(before, payments=(("REJECTED", None),))
                successes = [_of_payment(AuditAction.PAYMENT_REJECTED, order)]
            case _:
                reason, finding = {
                    "mismatch": ("amount_mismatch", AuditAction.PAYMENT_MISMATCH),
                    "limit": ("limit_exceeded", AuditAction.PAYMENT_LIMIT_EXCEEDED),
                    "late": ("reservation_expired", None),
                }[outcome]
                expected = _refunded(reason)
                successes = [_of_payment(refunded, order, reason)]
                if finding is not None:
                    findings = [_of_payment(finding, order, reason)]

        last_write = b"UPDATE payments" if outcome == "rejected" else b"INSERT INTO outbox_events"
        proxy.lose_answer_after(last_write, b"COMMIT", deliver=delivered)
        with pytest.raises(CommitOutcomeUnknown):
            await office.process(order.payment_id)
        assert await seed.books(order.held.id) == (expected if delivered else before)
        assert office.audit.events == [*findings, _unknown(order)]

        office.audit.events.clear()
        assert await office.process(order.payment_id) is not delivered
        assert await seed.books(order.held.id) == expected
        assert office.audit.events == ([] if delivered else [*findings, *successes])
