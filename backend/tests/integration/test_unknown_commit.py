"""The audit event of a COMMIT whose answer never came (14-logging.md; 15-errors.md; S-16).

Data is written through `seed`, which goes straight to PostgreSQL. asyncpg sends the text of a
statement only the first time a connection runs it, so the proxy sees each one exactly there.
"""

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any

import pytest
from sqlalchemy import select

from app.domain.audit import (
    ActorType,
    AuditAction,
    AuditEvent,
    Operation,
    Outcome,
    ResourceType,
)
from app.domain.events import Event, EventChanges, EventStatus
from app.domain.identity import subject_hash
from app.domain.ids import new_id
from app.domain.principal import Principal
from app.domain.reservations import Reservation, ReservationStatus
from app.domain.users import User
from app.infrastructure.db.models import (
    EventRow,
    PaymentRow,
    ReservationRow,
    TicketTypeRow,
    UserRow,
)
from app.infrastructure.db.unit_of_work import SqlTransactions
from app.ports.errors import CommitOutcomeUnknown
from app.ports.stock import StockCounter, StockReply
from app.services.callers import ResolveCaller
from app.services.organizer_events import (
    AddTicketType,
    CreateEvent,
    DeleteTicketType,
    GetOrganizerEvent,
    ListOrganizerEvents,
    NewEvent,
    NewTicketType,
    PublishEvent,
    UpdateEvent,
)
from app.services.reservations import GetReservation
from tests.fakes.audit import InMemoryAuditTrail
from tests.integration.box_office import LATER, BoxOffice, now, open_box_office
from tests.integration.conftest import Stack, random_peer, running_api
from tests.integration.lossy_proxy import LossyProxy, lossy_proxy

PEPPER = b"unit-test-pepper-0123456789abcdef"
DRAFT = {"status": EventStatus.DRAFT.value}


@dataclass(frozen=True)
class World:
    office: BoxOffice  # its database goes through the proxy
    seed: BoxOffice
    proxy: LossyProxy

    async def run[T](self, use: Callable[[SqlTransactions, InMemoryAuditTrail], Awaitable[T]]) -> T:
        async with self.office.infrastructure.resources.sessions() as session:
            return await use(SqlTransactions(session), self.office.audit)

    async def column(self, column: Any, key: Any, value: uuid.UUID) -> Any:
        """One column of a committed row, or None."""
        async with self.seed.engine.connect() as db:
            return (await db.scalars(select(column).where(key == value))).one_or_none()

    async def event_of(self, *capacities: int, **columns: Any) -> tuple[Event, list[uuid.UUID]]:
        event_id, types = await self.seed.event(*capacities, **columns)
        async with self.seed.infrastructure.resources.sessions() as session:
            async with SqlTransactions(session)() as uow:
                event = await uow.events.get(event_id)
        assert event is not None
        return event, types

    async def hold(self) -> tuple[User, Reservation]:
        event_id, [ticket] = await self.seed.event(10)
        buyer = await self.seed.buyer()
        return buyer, (await self.seed.reserve(buyer, event_id, {ticket: 2}, "k")).reservation

    async def payment(self) -> uuid.UUID:
        buyer, held = await self.hold()
        return (await self.seed.checkout(buyer, held.id)).payment_id


@pytest.fixture
async def world(migrated_stack: Stack) -> AsyncIterator[World]:
    settings = migrated_stack.settings
    async with (
        lossy_proxy(settings.db_host, settings.db_port) as proxy,
        open_box_office(settings, db_host="127.0.0.1", db_port=proxy.port) as office,
        open_box_office(settings) as seed,
    ):
        yield World(office, seed, proxy)


@dataclass(frozen=True)
class Attempt:
    run: Callable[[], Awaitable[object]]
    last_write: bytes
    expected: AuditEvent  # resource_id None: the use case creates it
    stored: Callable[[uuid.UUID], Awaitable[bool]]


def _unknown(
    operation: Operation, resource_type: ResourceType, resource_id: uuid.UUID | None = None
) -> AuditEvent:
    return AuditEvent(
        event=AuditAction.COMMIT_OUTCOME_UNKNOWN,
        operation=operation,
        outcome=Outcome.UNKNOWN,
        level="warning",
        resource_type=resource_type,
        resource_id=resource_id,
    )


# --- The operations that store a change -----------------------------------------------------------


async def _provision(w: World) -> Attempt:
    subject = str(new_id())
    principal = Principal("urn:test", subject, f"{subject}@example.com", True, frozenset())

    async def stored(user_id: uuid.UUID) -> bool:
        return await w.column(UserRow.auth_subject, UserRow.id, user_id) == subject

    return Attempt(
        lambda: w.run(lambda tx, audit: ResolveCaller(tx, audit, PEPPER).execute(principal)),
        b"UPDATE event_staff",
        replace(
            _unknown(Operation.USER_PROVISION, ResourceType.USER),
            actor_type=ActorType.BUYER,
            fields={"subject_hash": subject_hash(PEPPER, "urn:test", subject)},
        ),
        stored,
    )


async def _create_event(w: World) -> Attempt:
    organizer = await w.seed.buyer()
    new = NewEvent("t", "d", "c", "v", now() + LATER, None)

    async def stored(event_id: uuid.UUID) -> bool:
        return await w.column(EventRow.id, EventRow.id, event_id) is not None

    return Attempt(
        lambda: w.run(lambda tx, audit: CreateEvent(tx, audit, now).execute(organizer.id, new)),
        b"INSERT INTO events",
        _unknown(Operation.EVENT_CREATE, ResourceType.EVENT),
        stored,
    )


async def _edit_event(w: World) -> Attempt:
    event, _ = await w.event_of(10, **DRAFT)
    changes: EventChanges = {"title": "changed"}

    async def stored(event_id: uuid.UUID) -> bool:
        return bool(await w.column(EventRow.title, EventRow.id, event_id) == "changed")

    return Attempt(
        lambda: w.run(
            lambda tx, audit: UpdateEvent(tx, audit, now).execute(
                event.organizer_id, event.id, changes
            )
        ),
        b"UPDATE events",
        _unknown(Operation.EVENT_UPDATE, ResourceType.EVENT, event.id),
        stored,
    )


async def _publish_event(w: World) -> Attempt:
    event, _ = await w.event_of(10, **DRAFT)

    async def stored(event_id: uuid.UUID) -> bool:
        return bool(await w.column(EventRow.status, EventRow.id, event_id) == "PUBLISHED")

    return Attempt(
        lambda: w.run(
            lambda tx, audit: PublishEvent(
                tx, audit, w.office.stock, w.office.failures, now
            ).execute(event.organizer_id, event.id)
        ),
        b"INSERT INTO outbox_events",
        _unknown(Operation.EVENT_PUBLISH, ResourceType.EVENT, event.id),
        stored,
    )


async def _create_ticket_type(w: World) -> Attempt:
    event, _ = await w.event_of(**DRAFT)
    new = NewTicketType("General", 100, 5)

    async def stored(type_id: uuid.UUID) -> bool:
        return await w.column(TicketTypeRow.id, TicketTypeRow.id, type_id) is not None

    return Attempt(
        lambda: w.run(
            lambda tx, audit: AddTicketType(tx, audit).execute(event.organizer_id, event.id, new)
        ),
        b"INSERT INTO ticket_types",
        _unknown(Operation.TICKET_TYPE_CREATE, ResourceType.TICKET_TYPE),
        stored,
    )


async def _delete_ticket_type(w: World) -> Attempt:
    event, [ticket] = await w.event_of(10, **DRAFT)

    async def stored(type_id: uuid.UUID) -> bool:
        return await w.column(TicketTypeRow.id, TicketTypeRow.id, type_id) is None

    return Attempt(
        lambda: w.run(
            lambda tx, audit: DeleteTicketType(tx, audit).execute(
                event.organizer_id, event.id, ticket
            )
        ),
        b"DELETE FROM ticket_types",
        _unknown(Operation.TICKET_TYPE_DELETE, ResourceType.TICKET_TYPE, ticket),
        stored,
    )


def _in_status(w: World, status: ReservationStatus) -> Callable[[uuid.UUID], Awaitable[bool]]:
    async def stored(reservation_id: uuid.UUID) -> bool:
        found = await w.column(ReservationRow.status, ReservationRow.id, reservation_id)
        return bool(found == status.value)

    return stored


async def _reserve(w: World) -> Attempt:
    event_id, [ticket] = await w.seed.event(10)
    buyer = await w.seed.buyer()
    return Attempt(
        lambda: w.office.reserve(buyer, event_id, {ticket: 2}),
        b"INSERT INTO reservation_items",
        _unknown(Operation.RESERVATION_CREATE, ResourceType.RESERVATION),
        _in_status(w, ReservationStatus.HELD),
    )


async def _cancel(w: World) -> Attempt:
    buyer, held = await w.hold()
    return Attempt(
        lambda: w.office.cancel(buyer, held.id),
        b"UPDATE ticket_types",
        _unknown(Operation.RESERVATION_CANCEL, ResourceType.RESERVATION, held.id),
        _in_status(w, ReservationStatus.CANCELLED),
    )


async def _expire(w: World) -> Attempt:
    _, held = await w.hold()
    w.office.clock = lambda: held.expires_at
    return Attempt(
        lambda: w.office.expire(held.id),
        b"INSERT INTO outbox_events",
        replace(
            _unknown(Operation.RESERVATION_EXPIRE, ResourceType.RESERVATION, held.id),
            actor_type=ActorType.SYSTEM,
        ),
        _in_status(w, ReservationStatus.EXPIRED),
    )


async def _checkout(w: World) -> Attempt:
    buyer, held = await w.hold()

    async def stored(payment_id: uuid.UUID) -> bool:
        return await w.column(PaymentRow.id, PaymentRow.id, payment_id) is not None

    return Attempt(
        lambda: w.office.checkout(buyer, held.id),
        b"INSERT INTO payments",
        _unknown(Operation.PAYMENT_CHECKOUT, ResourceType.PAYMENT),
        stored,
    )


async def _store_decision(w: World) -> Attempt:
    payment_id = await w.payment()
    decision = await w.seed.approval(payment_id)

    async def stored(payment_id: uuid.UUID) -> bool:
        found = await w.column(PaymentRow.raw_payload, PaymentRow.id, payment_id)
        return bool(found == decision.to_stored())

    return Attempt(
        lambda: w.office.decide(decision),
        b"UPDATE payments",
        replace(
            _unknown(Operation.PAYMENT_RECEIVE, ResourceType.PAYMENT, payment_id),
            actor_type=ActorType.GATEWAY,
        ),
        stored,
    )


async def _process_payment(w: World) -> Attempt:
    """Two successes, one line; its findings are in test_process_payment.py."""
    payment_id = await w.payment()
    await w.seed.decide(await w.seed.approval(payment_id))

    async def stored(payment_id: uuid.UUID) -> bool:
        return bool(await w.column(PaymentRow.status, PaymentRow.id, payment_id) == "APPROVED")

    return Attempt(
        lambda: w.office.process(payment_id),
        b"INSERT INTO outbox_events",
        replace(
            _unknown(Operation.PAYMENT_PROCESS, ResourceType.PAYMENT, payment_id),
            actor_type=ActorType.GATEWAY,
        ),
        stored,
    )


OPERATIONS = [
    _provision,
    _create_event,
    _edit_event,
    _publish_event,
    _create_ticket_type,
    _delete_ticket_type,
    _reserve,
    _cancel,
    _expire,
    _checkout,
    _store_decision,
    _process_payment,
]
each_operation = pytest.mark.parametrize("prepare", OPERATIONS, ids=lambda p: p.__name__[1:])


def _only_event(w: World, attempt: Attempt) -> uuid.UUID:
    """The resource of the one event recorded, once everything else in it is as expected."""
    [event] = w.office.audit.events
    assert event.resource_id is not None
    expected = attempt.expected
    if expected.resource_id is None:
        expected = replace(expected, resource_id=event.resource_id)
    if expected.operation is Operation.USER_PROVISION:
        expected = replace(expected, actor_id=event.resource_id)
    assert event == expected
    return event.resource_id


@pytest.mark.parametrize("delivered", [True, False], ids=["stored", "not_stored"])
@each_operation
async def test_a_lost_commit_answer_is_audited_as_unknown(
    world: World, prepare: Callable[[World], Awaitable[Attempt]], delivered: bool
) -> None:
    attempt = await prepare(world)
    world.proxy.lose_answer_after(attempt.last_write, b"COMMIT", deliver=delivered)
    with pytest.raises(CommitOutcomeUnknown):
        await attempt.run()
    assert await attempt.stored(_only_event(world, attempt)) is delivered


@each_operation
async def test_a_cancellation_during_commit_is_audited_as_unknown(
    world: World, prepare: Callable[[World], Awaitable[Attempt]]
) -> None:
    attempt = await prepare(world)
    world.proxy.lose_answer_after(attempt.last_write, b"COMMIT", cut=False)
    request = asyncio.ensure_future(attempt.run())
    async with asyncio.timeout(10):
        await world.proxy.lost.wait()
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    assert await attempt.stored(_only_event(world, attempt))


async def test_an_expiry_that_was_not_stored_expires_on_its_retry(world: World) -> None:
    buyer, held = await world.hold()
    [item] = held.items
    world.office.clock = lambda: held.expires_at
    world.proxy.lose_answer_after(b"INSERT INTO outbox_events", b"COMMIT", deliver=False)
    with pytest.raises(CommitOutcomeUnknown):
        await world.office.expire(held.id)
    # Nothing follows an unknown COMMIT, so the retry releases and counts once.
    assert await world.seed.state(item.ticket_type_id) == (2, 8)
    assert await world.office.expire(held.id) is True
    assert await world.seed.state(item.ticket_type_id) == (0, 10)
    assert await world.seed.abandoned(buyer, held.event_id) == 1
    assert [event.event for event in world.office.audit.events] == [
        AuditAction.COMMIT_OUTCOME_UNKNOWN,
        AuditAction.RESERVATION_EXPIRED,
    ]


# --- A known COMMIT: the audit event comes before anything else ----------------------------------


class _Journal(InMemoryAuditTrail):
    """Writes down, in order, the audit events and the calls to the ports it watches."""

    def __init__(self) -> None:
        super().__init__()
        self.steps: list[str] = []

    def record(self, event: AuditEvent) -> None:
        self.steps.append(event.event.value)
        super().record(event)

    def watch(self, port: Any) -> Any:
        steps = self.steps

        class Watched:
            def __getattr__(self, name: str) -> Any:
                steps.append(name)
                return getattr(port, name)

        return Watched()


async def test_the_audit_event_comes_first_after_the_commit(world: World) -> None:
    office = world.seed
    event, [ticket] = await world.event_of(10, **DRAFT)
    buyer = await office.buyer()
    journal = office.audit = _Journal()
    office.stock, office.tasks = journal.watch(office.stock), journal.watch(office.tasks)
    office.abandonments = journal.watch(office.abandonments)

    def steps() -> list[str]:
        seen = journal.steps.copy()
        journal.steps.clear()
        return seen

    async with office.infrastructure.resources.sessions() as session:
        await PublishEvent(
            SqlTransactions(session), journal, office.stock, office.failures, now
        ).execute(event.organizer_id, event.id)
    assert steps() == ["event.published", "initialise"]
    held = (await office.reserve(buyer, event.id, {ticket: 1})).reservation
    # The penalty and the Redis units come before the transaction.
    assert steps() == ["cooldown_s", "reserve", "reservation.created", "expire_reservation"]
    await office.cancel(buyer, held.id)
    assert steps() == ["reservation.cancelled", "record", "release"]
    held = (await office.reserve(buyer, event.id, {ticket: 1})).reservation
    steps()
    paid = await office.checkout(buyer, held.id)
    assert steps() == ["payment.checkout_started"]
    await office.decide(await office.approval(paid.payment_id))
    assert steps() == ["payment.webhook_accepted", "process_payment"]
    other = await office.buyer()
    bought = (await office.reserve(other, event.id, {ticket: 1})).reservation
    paid = await office.checkout(other, bought.id)
    await office.decide(await office.approval(paid.payment_id))
    steps()
    await office.process(paid.payment_id)
    # Nothing is sent and Redis is not touched: its units left when they were reserved.
    assert steps() == ["payment.approved", "reservation.confirmed"]
    office.clock = lambda: held.expires_at
    await office.expire(held.id)
    assert steps() == ["reservation.expired", "record", "release"]


# --- Nothing to store: no event, even when the COMMIT is lost -------------------------------------


type Idle = tuple[Callable[[], Awaitable[object]], bytes]


async def _read_event(w: World) -> Idle:
    event, _ = await w.event_of(10)
    use = GetOrganizerEvent
    return (
        lambda: w.run(lambda tx, audit: use(tx, audit).execute(event.organizer_id, event.id)),
        b"FROM ticket_types",
    )


async def _list_events(w: World) -> Idle:
    event, _ = await w.event_of(10)
    use = ListOrganizerEvents
    return (
        lambda: w.run(
            lambda tx, audit: use(tx, audit).execute(event.organizer_id, page=1, page_size=5)
        ),
        b"FROM events",
    )


async def _read_reservation(w: World) -> Idle:
    buyer, held = await w.hold()
    return (
        lambda: w.run(lambda tx, audit: GetReservation(tx, audit, now).execute(buyer.id, held.id)),
        b"FROM ticket_types",
    )


async def _known_caller(w: World) -> Idle:
    user = await w.seed.buyer()
    principal = Principal("urn:test", str(user.id), user.email, True, frozenset())
    return (
        lambda: w.run(lambda tx, audit: ResolveCaller(tx, audit, PEPPER).execute(principal)),
        b"FROM users",
    )


async def _unchanged_edit(w: World) -> Idle:
    event, _ = await w.event_of(10)
    changes: EventChanges = {"title": event.title}
    return (
        lambda: w.run(
            lambda tx, audit: UpdateEvent(tx, audit, now).execute(
                event.organizer_id, event.id, changes
            )
        ),
        b"FROM ticket_types",
    )


async def _repeated_cancel(w: World) -> Idle:
    buyer, held = await w.hold()
    await w.seed.cancel(buyer, held.id)
    return lambda: w.office.cancel(buyer, held.id), b"FROM reservations"


async def _replay(w: World) -> Idle:
    buyer, held = await w.hold()
    units = {item.ticket_type_id: item.quantity for item in held.items}
    return lambda: w.office.reserve(buyer, held.event_id, units, "k"), b"FROM reservations"


class _StockAfter:
    """The real counter, after something else has happened."""

    def __init__(self, real: StockCounter, first: Callable[[], Awaitable[object]]) -> None:
        self._real, self._first = real, first

    async def reserve(self, units: Mapping[uuid.UUID, int]) -> StockReply:
        await self._first()
        return await self._real.reserve(units)


async def _replay_under_the_lock(w: World) -> Idle:
    # The same request is stored between the first lookup and the one behind the advisory lock.
    event_id, [ticket] = await w.seed.event(10)
    buyer = await w.seed.buyer()

    async def first() -> None:
        await w.seed.reserve(buyer, event_id, {ticket: 2}, "k")

    w.office.stock = _StockAfter(w.office.stock, first)  # type: ignore[assignment]
    return (
        lambda: w.office.reserve(buyer, event_id, {ticket: 2}, "k"),
        b"pg_advisory_xact_lock",
    )


async def _expire_again(w: World) -> Idle:
    _, held = await w.hold()
    w.seed.clock = lambda: held.expires_at
    assert await w.seed.expire(held.id)
    return lambda: w.office.expire(held.id), b"FROM reservations"


async def _expire_too_early(w: World) -> Idle:
    _, held = await w.hold()
    return lambda: w.office.expire(held.id), b"FROM reservations"


async def _repeated_checkout(w: World) -> Idle:
    buyer, held = await w.hold()
    await w.seed.checkout(buyer, held.id)
    return lambda: w.office.checkout(buyer, held.id), b"FROM payments"


async def _repeated_decision(w: World) -> Idle:
    decision = await w.seed.approval(await w.payment())
    await w.seed.decide(decision)
    return lambda: w.office.decide(decision), b"FROM payments"


async def _conflicting_decision(w: World) -> Idle:
    decision = await w.seed.approval(await w.payment())
    await w.seed.decide(decision)
    return lambda: w.office.decide(replace(decision, amount_cents=1)), b"FROM payments"


async def _unknown_payment(w: World) -> Idle:
    decision = replace(await w.seed.approval(await w.payment()), provider_ref=new_id())
    return lambda: w.office.decide(decision), b"FROM payments"


async def _payment_without_a_decision(w: World) -> Idle:
    payment_id = await w.payment()
    return lambda: w.office.process(payment_id), b"FROM payments"


async def _processed_payment(w: World) -> Idle:
    payment_id = await w.payment()
    await w.seed.decide(await w.seed.approval(payment_id))
    assert await w.seed.process(payment_id)
    return lambda: w.office.process(payment_id), b"FROM payments"


@pytest.mark.parametrize(
    "prepare",
    [
        _read_event,
        _list_events,
        _read_reservation,
        _known_caller,
        _unchanged_edit,
        _repeated_cancel,
        _replay,
        _replay_under_the_lock,
        _expire_again,
        _expire_too_early,
        _repeated_checkout,
        _repeated_decision,
        _conflicting_decision,
        _unknown_payment,
        _payment_without_a_decision,
        _processed_payment,
    ],
    ids=lambda p: p.__name__[1:],
)
async def test_a_lost_commit_that_stores_nothing_is_not_audited(
    world: World, prepare: Callable[[World], Awaitable[Idle]]
) -> None:
    run, last_statement = await prepare(world)
    world.proxy.lose_answer_after(last_statement, b"COMMIT")
    with pytest.raises(CommitOutcomeUnknown):
        await run()
    assert world.office.audit.events == []


# --- The lines a request leaves -------------------------------------------------------------------


@pytest.mark.logging
@pytest.mark.parametrize("action", ["user.provision", "event.publish", "reservation.create"])
async def test_the_request_answers_503_and_leaves_one_unknown_line(
    migrated_stack: Stack, capsys: pytest.CaptureFixture[str], action: str
) -> None:
    settings = migrated_stack.settings.model_copy(update={"log_format": "json"})
    email, key = f"{new_id()}@example.com", f"key-{new_id()}"
    async with (
        lossy_proxy(settings.db_host, settings.db_port) as proxy,
        open_box_office(settings) as seed,
        running_api(
            settings.model_copy(update={"db_host": "127.0.0.1", "db_port": proxy.port}),
            random_peer(),
            real_logs=True,
        ) as api,
    ):
        headers = api.auth(email, "organizer")
        url, body, last_write = "/api/v1/me", None, b"UPDATE event_staff"
        if action != "user.provision":
            user_id = (await api.client.get(url, headers=headers)).json()["id"]
        if action == "event.publish":
            status = {"status": "DRAFT", "organizer_id": uuid.UUID(user_id)}
            event_id, _ = await seed.event(10, **status)
            url = f"/api/v1/events/{event_id}/publish"
            last_write = b"INSERT INTO outbox_events"
        elif action == "reservation.create":
            event_id, [ticket] = await seed.event(10)
            url = "/api/v1/reservations"
            items = [{"ticket_type_id": str(ticket), "quantity": 2}]
            body = {"event_id": str(event_id), "items": items}
            headers["Idempotency-Key"] = key
            last_write = b"INSERT INTO reservation_items"
        capsys.readouterr()
        proxy.lose_answer_after(last_write, b"COMMIT")
        method = "GET" if action == "user.provision" else "POST"
        response = await api.client.request(method, url, headers=headers, json=body)
        output = capsys.readouterr().out

    request_id = response.headers["X-Request-ID"]
    assert (response.status_code, response.headers["Retry-After"]) == (503, "5")
    assert response.json() == {
        "type": "https://ticketlab.dev/errors/service_unavailable",
        "title": "Service temporarily unavailable",
        "status": 503,
        "code": "service_unavailable",
        "retry_after_s": 5,
        "request_id": request_id,
    }
    lines = [json.loads(line) for line in output.splitlines() if line.startswith("{")]
    severe = [line for line in lines if line["level"] in {"warning", "error", "critical"}]
    [audited, error] = severe
    assert (error["event"], error["level"], error["exc_type"]) == (
        "dependency.unavailable",
        "error",
        "CommitOutcomeUnknown",
    )
    assert error["request_id"] == audited["request_id"] == request_id
    assert [line for line in lines if line["logger"] == "ticketlab.audit"] == [audited]
    assert (audited["event"], audited["outcome"], audited["level"], audited["action"]) == (
        "commit.outcome_unknown",
        "unknown",
        "warning",
        action,
    )
    # Nothing beyond the schema: no exception text and none of the success event's own fields.
    base = {"timestamp", "level", "logger", "event", "service", "env", "version", "request_id"}
    base |= {"ip_hash", "actor_type", "actor_id", "action", "resource_type", "resource_id"}
    extra = {"subject_hash"} if action == "user.provision" else set()
    assert set(audited) == base | extra | {"outcome"}
    if action == "user.provision":
        assert (audited["actor_type"], audited["actor_id"]) == ("buyer", audited["resource_id"])
    else:
        assert (audited["actor_type"], audited["actor_id"]) == ("organizer", user_id)
    assert email not in output and key not in output
