"""sweep_unapplied_payments (05-async.md; ADR 0019).

The database is shared, so each test sweeps in a past of its own that no other row reaches. It is
later than the pasts of test_recovery.py, whose sweeps must not find the holds left here.
"""

import asyncio
import itertools
import uuid
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import event, insert, select, text, update

from app.domain.ids import new_id
from app.domain.payments import DecisionStatus
from app.infrastructure.db.models import PaymentRow, ReservationRow
from app.ports.errors import CommitOutcomeUnknown, DependencyUnavailable
from app.services.recovery import PAYMENT_SWEEP_LIMIT
from tests.fakes.tasks import InMemoryTaskDispatcher
from tests.integration.box_office import CARD, BoxOffice, open_box_office
from tests.integration.conftest import Stack
from tests.integration.lossy_proxy import lossy_proxy

_past = (datetime(2015, 1, 1, tzinfo=UTC) - timedelta(days=n) for n in itertools.count())
MINUTE = timedelta(minutes=1)


@pytest.fixture
async def office(migrated_stack: Stack) -> AsyncIterator[BoxOffice]:
    async with open_box_office(migrated_stack.settings) as opened:
        _at(opened, next(_past))
        yield opened


def _at(office: BoxOffice, moment: datetime) -> None:
    office.clock = lambda: moment


def _sent(office: BoxOffice) -> list[uuid.UUID]:
    assert {sent.task for sent in office.tasks.dispatched} <= {"process_payment"}
    return [sent.args[0] for sent in office.tasks.dispatched]


async def _decided(
    office: BoxOffice, *, status: DecisionStatus = DecisionStatus.APPROVED
) -> tuple[uuid.UUID, uuid.UUID]:
    """A payment and its reservation. The decision is stored and its message was lost."""
    event_id, [ticket] = await office.event(10)
    buyer = await office.buyer()
    held = (await office.reserve(buyer, event_id, {ticket: 2})).reservation
    paid = await office.checkout(buyer, held.id)
    await office.decide(await office.approval(paid.payment_id, status=status))
    office.tasks = InMemoryTaskDispatcher()
    return paid.payment_id, held.id


async def _recovery(office: BoxOffice, payment_id: uuid.UUID) -> tuple[timedelta, int]:
    """How long until it is due again, and its attempts."""
    row = await office.payment(payment_id)
    return row.recover_at - office.clock(), row.recovery_attempts


async def _set(office: BoxOffice, payment_id: uuid.UUID, **values: object) -> None:
    async with office.engine.begin() as db:
        await db.execute(update(PaymentRow).where(PaymentRow.id == payment_id).values(**values))


async def _broken(office: BoxOffice, count: int, *, due: datetime) -> Sequence[uuid.UUID]:
    """Payments that no run can apply: their stored decision cannot be read.

    Their reservations are over, so the sweep of reservations never finds them.
    """
    event_id, _ = await office.event(1)
    buyer = await office.buyer()
    ids = [new_id() for _ in range(count)]
    reservations = [
        {
            "id": new_id(),
            "buyer_id": buyer.id,
            "event_id": event_id,
            "status": "EXPIRED",
            "expires_at": due,
            "total_cents": 1500,
            "idempotency_key": str(new_id()),
            "idempotency_fingerprint": "0" * 64,
        }
        for _ in ids
    ]
    async with office.engine.begin() as db:
        await db.execute(insert(ReservationRow), reservations)
        await db.execute(
            insert(PaymentRow),
            [
                {
                    "id": id_,
                    "reservation_id": reservation["id"],
                    "provider_ref": new_id(),
                    "status": "PENDING",
                    "amount_cents": 1500,
                    "currency": "ARS",
                    "raw_payload": {},
                    "payment_fingerprint": CARD,
                    "decided_at": due - MINUTE,
                    "recover_at": due,
                }
                for id_, reservation in zip(ids, reservations, strict=True)
            ],
        )
    return ids


@pytest.mark.parametrize("status", list(DecisionStatus))
async def test_a_lost_decision_is_sent_and_applied_once(
    office: BoxOffice, status: DecisionStatus
) -> None:
    payment_id, reservation_id = await _decided(office, status=status)
    stored_at = office.clock()
    _at(office, stored_at + timedelta(seconds=59))
    assert (await office.sweep_payments()).enqueued == 0  # its first message may still be coming
    _at(office, stored_at + MINUTE)
    result = await office.sweep_payments()
    assert (result.enqueued, result.failure) == (1, None)
    assert _sent(office) == [payment_id]
    assert [await office.process(payment_id), await office.process(payment_id)] == [True, False]
    _at(office, stored_at + timedelta(minutes=30))
    assert (await office.sweep_payments()).enqueued == 0
    [(applied, reason)] = (await office.books(reservation_id)).payments
    assert (applied, reason) == (status.name, None)


async def test_a_payment_without_a_decision_is_not_sent(office: BoxOffice) -> None:
    event_id, [ticket] = await office.event(10)
    buyer = await office.buyer()
    held = (await office.reserve(buyer, event_id, {ticket: 1})).reservation
    paid = await office.checkout(buyer, held.id)
    await _set(office, paid.payment_id, recover_at=office.clock() - MINUTE)
    office.tasks = InMemoryTaskDispatcher()
    assert (await office.sweep_payments()).enqueued == 0


@pytest.mark.parametrize(
    ("attempts", "wait_s"),
    [(0, 60), (1, 120), (2, 240), (5, 1920), (6, 3600), (7, 3600), (1000, 3600)],
)
async def test_each_attempt_waits_twice_as_long_up_to_an_hour(
    office: BoxOffice, attempts: int, wait_s: int
) -> None:
    # 2^38 minutes is out of range for an interval: a payment that old could never move again.
    payment_id, _ = await _decided(office)
    await _set(office, payment_id, recovery_attempts=attempts, recover_at=office.clock())
    result = await office.sweep_payments()
    assert (result.enqueued, result.failure) == (1, None)
    assert await _recovery(office, payment_id) == (timedelta(seconds=wait_s), attempts + 1)


async def test_payments_that_always_fail_do_not_starve_a_new_one(office: BoxOffice) -> None:
    start = office.clock()
    broken = await _broken(office, PAYMENT_SWEEP_LIMIT + 20, due=start - MINUTE)
    new, reservation_id = await _decided(office)  # due after all of them
    runs = []
    for minute in (1, 2):
        _at(office, start + minute * MINUTE)
        office.tasks = InMemoryTaskDispatcher()
        assert (await office.sweep_payments()).enqueued == PAYMENT_SWEEP_LIMIT
        runs.append(_sent(office))
        for payment_id in set(runs[-1]) - {new}:
            with pytest.raises(ValueError, match="five fields"):
                await office.process(payment_id)
    first, second = runs
    assert set(first) < set(broken)  # the oldest take the whole first run
    assert set(second[:20]) == set(broken) - set(first)
    assert second[20] == new  # before any of them comes back
    assert await office.process(new) is True
    assert (await office.books(reservation_id)).reservation == "CONFIRMED"


async def test_the_oldest_go_first_and_a_run_has_a_limit(office: BoxOffice) -> None:
    due = office.clock()
    late = await _broken(office, 1, due=due)
    early = await _broken(office, PAYMENT_SWEEP_LIMIT, due=due - MINUTE)
    assert (await office.sweep_payments()).enqueued == PAYMENT_SWEEP_LIMIT
    assert set(_sent(office)) == set(early)
    office.tasks = InMemoryTaskDispatcher()
    await office.sweep_payments()
    assert _sent(office) == list(late)


class _BrokerFailsAt(InMemoryTaskDispatcher):
    def __init__(self, failing: int) -> None:
        super().__init__()
        self.attempts, self._failing = 0, failing

    async def process_payment(self, payment_id: uuid.UUID) -> None:
        self.attempts += 1
        self.available = self.attempts < self._failing
        await super().process_payment(payment_id)


@pytest.mark.parametrize("failing", [1, 3])
async def test_the_sweep_stops_at_the_first_broker_failure(office: BoxOffice, failing: int) -> None:
    now = office.clock()
    ids = [id_ for n in range(5) for id_ in await _broken(office, 1, due=now - (5 - n) * MINUTE)]
    office.tasks = _BrokerFailsAt(failing)
    result = await office.sweep_payments()
    assert result.enqueued == failing - 1
    assert isinstance(result.failure, DependencyUnavailable)
    assert office.tasks.attempts == failing  # each failed publish may take 5 s
    # What was not confirmed is still due, with no attempt counted.
    assert [(await office.payment(id_)).recovery_attempts for id_ in ids] == [
        int(n < failing - 1) for n in range(5)
    ]
    office.tasks = InMemoryTaskDispatcher()
    assert (await office.sweep_payments()).enqueued == 5 - (failing - 1)
    assert _sent(office) == ids[failing - 1 :]


async def test_two_sweeps_at_once_only_repeat_messages(office: BoxOffice) -> None:
    payment_id, reservation_id = await _decided(office)
    _at(office, office.clock() + MINUTE)
    both_read = asyncio.Barrier(2)

    class Together(InMemoryTaskDispatcher):
        async def process_payment(self, payment_id: uuid.UUID) -> None:
            await both_read.wait()  # neither has moved the payment back yet
            await super().process_payment(payment_id)

    office.tasks = Together()
    async with asyncio.timeout(10):
        sweeps = await asyncio.gather(office.sweep_payments(), office.sweep_payments())
    assert [(result.enqueued, result.failure) for result in sweeps] == [(1, None), (1, None)]
    assert await _recovery(office, payment_id) == (2 * MINUTE, 2)
    assert [await office.process(id_) for id_ in _sent(office)] == [True, False]
    assert (await office.books(reservation_id)).units == ((0, 2),)


async def test_a_payment_applied_while_the_sweep_waits_is_not_moved(office: BoxOffice) -> None:
    payment_id, _ = await _decided(office)
    _at(office, office.clock() + MINUTE)
    before = await office.payment(payment_id)
    async with office.engine.connect() as worker:  # process_payment, before its COMMIT
        await worker.execute(
            select(PaymentRow.id).where(PaymentRow.id == payment_id).with_for_update()
        )
        sweep = asyncio.create_task(office.sweep_payments())
        [blocked] = await office.wait_until_all_block([sweep])
        assert blocked.startswith("UPDATE payments SET")
        await worker.execute(
            update(PaymentRow).where(PaymentRow.id == payment_id).values(status="REJECTED")
        )
        await worker.commit()
    assert (await sweep).enqueued == 1
    after = await office.payment(payment_id)
    assert (after.recover_at, after.recovery_attempts) == (before.recover_at, 0)


async def test_the_sweep_reads_without_locks(office: BoxOffice) -> None:
    payment_id, _ = await _decided(office)
    _at(office, office.clock() + MINUTE)
    async with office.engine.connect() as other:
        await other.execute(
            select(PaymentRow.id).where(PaymentRow.id == payment_id).with_for_update()
        )
        office.tasks = _BrokerFailsAt(1)
        result = await office.without_waiting(office.sweep_payments())
    assert isinstance(result.failure, DependencyUnavailable)


@pytest.mark.parametrize("stored", [True, False], ids=["stored", "not stored"])
async def test_an_unknown_commit_of_the_move_stops_the_run(
    migrated_stack: Stack, stored: bool
) -> None:
    settings = migrated_stack.settings
    async with (
        lossy_proxy(settings.db_host, settings.db_port) as proxy,
        open_box_office(settings, db_host="127.0.0.1", db_port=proxy.port) as office,
    ):
        _at(office, next(_past))
        now = office.clock()
        first, second = [(await _broken(office, 1, due=now - n * MINUTE))[0] for n in (2, 1)]
        proxy.lose_answer_after(b"UPDATE payments", b"COMMIT", deliver=stored)
        result = await office.sweep_payments()
        assert proxy.lost.is_set()
        assert result.enqueued == 1  # the broker has the message, whatever happened to the row
        assert isinstance(result.failure, CommitOutcomeUnknown)
        assert _sent(office) == [first]
        assert (await office.payment(first)).recovery_attempts == int(stored)
        office.tasks = InMemoryTaskDispatcher()
        await office.sweep_payments()
        assert _sent(office) == ([second] if stored else [first, second])


async def test_the_sweep_uses_its_partial_index(office: BoxOffice) -> None:
    read: list[tuple[str, Any]] = []

    def remember(_connection: Any, _cursor: Any, statement: str, values: Any, *_: Any) -> None:
        read.append((statement, values))

    engine = office.infrastructure.resources.engine.sync_engine
    event.listen(engine, "before_cursor_execute", remember)
    await office.sweep_payments()
    [(statement, values)] = read  # what due_ids really sends
    async with office.engine.connect() as db:
        await db.execute(text("SET LOCAL enable_seqscan = off"))
        plan = await db.exec_driver_sql(f"EXPLAIN {statement}", values)
    assert "ix_payments_recover_at" in "\n".join(plan.scalars())
