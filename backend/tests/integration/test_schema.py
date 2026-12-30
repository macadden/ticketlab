"""The migrated schema on real PostgreSQL: grants (S-11) and the key constraints."""

import re
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import sqlalchemy.exc
from sqlalchemy import CheckConstraint, delete, insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from app.domain.ids import new_id
from app.domain.payments import RefundReason
from app.infrastructure.db.base import Base
from app.infrastructure.db.engine import database_url
from app.infrastructure.db.models import (
    EventRow,
    EventStaffRow,
    OutboxEventRow,
    PaymentRow,
    ReservationItemRow,
    ReservationRow,
    TicketRow,
    TicketTypeRow,
    UserRow,
)
from tests.integration.conftest import Stack

DELETE_ALLOWED = {"event_staff", "ticket_types"}
STARTS_AT = datetime(2030, 1, 1, 21, tzinfo=UTC)


@pytest.fixture
async def app_db(migrated_stack: Stack) -> AsyncIterator[AsyncConnection]:
    """A connection as ticketlab_app whose transaction is always rolled back."""
    engine = create_async_engine(database_url(migrated_stack.settings))
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                yield connection
            finally:
                await transaction.rollback()
    finally:
        await engine.dispose()


async def _user(db: AsyncConnection) -> uuid.UUID:
    user_id = new_id()
    await db.execute(
        insert(UserRow).values(
            id=user_id,
            auth_issuer="urn:test",
            auth_subject=str(user_id),
            email=f"{user_id}@example.com",
            identity_hash=user_id.hex * 2,
        )
    )
    return user_id


async def _event(db: AsyncConnection, organizer_id: uuid.UUID) -> uuid.UUID:
    event_id = new_id()
    await db.execute(
        insert(EventRow).values(
            id=event_id,
            organizer_id=organizer_id,
            title="t",
            description="d",
            city="c",
            venue="v",
            starts_at=STARTS_AT,
        )
    )
    return event_id


async def _ticket_type(db: AsyncConnection, event_id: uuid.UUID, **values: Any) -> uuid.UUID:
    ticket_type_id = new_id()
    row = {"name": "General", "price_cents": 1000, "capacity": 10, **values}
    await db.execute(insert(TicketTypeRow).values(id=ticket_type_id, event_id=event_id, **row))
    return ticket_type_id


async def _reservation(db: AsyncConnection, buyer: uuid.UUID, event: uuid.UUID) -> uuid.UUID:
    reservation_id = new_id()
    await db.execute(
        insert(ReservationRow).values(
            id=reservation_id,
            buyer_id=buyer,
            event_id=event,
            status="HELD",
            expires_at=STARTS_AT,
            total_cents=1000,
            idempotency_key=str(reservation_id),
            idempotency_fingerprint="0" * 64,
        )
    )
    return reservation_id


async def test_s11_app_role_privileges_are_exactly_the_spec(app_db: AsyncConnection) -> None:
    privileges = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
    for table in Base.metadata.tables:
        granted = {
            privilege
            for privilege in privileges
            if await app_db.scalar(
                text("SELECT has_table_privilege(current_user, :t, :p)"),
                {"t": table, "p": privilege},
            )
        }
        expected = {"SELECT", "INSERT", "UPDATE"} | (
            {"DELETE"} if table in DELETE_ALLOWED else set()
        )
        assert granted == expected, table


async def test_s11_app_role_cannot_touch_the_migration_history(app_db: AsyncConnection) -> None:
    with pytest.raises(sqlalchemy.exc.ProgrammingError, match="permission denied"):
        await app_db.execute(text("SELECT version_num FROM alembic_version"))


async def test_s11_delete_works_on_ticket_types_and_event_staff(app_db: AsyncConnection) -> None:
    user = await _user(app_db)
    event = await _event(app_db, user)
    ticket_type = await _ticket_type(app_db, event)
    await app_db.execute(
        insert(EventStaffRow).values(
            event_id=event, email_normalized="staff@example.com", granted_by=user
        )
    )
    types = await app_db.execute(delete(TicketTypeRow).where(TicketTypeRow.id == ticket_type))
    staff = await app_db.execute(delete(EventStaffRow).where(EventStaffRow.event_id == event))
    assert (types.rowcount, staff.rowcount) == (1, 1)


@pytest.mark.parametrize("table", sorted(set(Base.metadata.tables) - DELETE_ALLOWED))
async def test_s11_delete_is_denied_everywhere_else(app_db: AsyncConnection, table: str) -> None:
    with pytest.raises(sqlalchemy.exc.ProgrammingError, match="permission denied"):
        await app_db.execute(delete(Base.metadata.tables[table]))


async def test_a_reserved_ticket_type_cannot_be_deleted(app_db: AsyncConnection) -> None:
    # The foreign key is the last barrier behind the DRAFT rule (D1).
    user = await _user(app_db)
    event = await _event(app_db, user)
    ticket_type = await _ticket_type(app_db, event)
    reservation = await _reservation(app_db, user, event)
    await app_db.execute(
        insert(ReservationItemRow).values(
            reservation_id=reservation,
            ticket_type_id=ticket_type,
            quantity=1,
            unit_price_cents=1000,
        )
    )
    with pytest.raises(
        sqlalchemy.exc.IntegrityError, match="fk_reservation_items_ticket_type_id_ticket_types"
    ):
        await app_db.execute(delete(TicketTypeRow).where(TicketTypeRow.id == ticket_type))


async def test_capacity_check_refuses_an_oversell(app_db: AsyncConnection) -> None:
    event = await _event(app_db, await _user(app_db))
    ticket_type = await _ticket_type(app_db, event, sold=6, held=4)
    with pytest.raises(sqlalchemy.exc.IntegrityError, match="ck_ticket_types_stock"):
        await app_db.execute(
            update(TicketTypeRow).where(TicketTypeRow.id == ticket_type).values(held=5)
        )


@pytest.mark.parametrize(
    ("values", "constraint"),
    [
        ({"price_cents": -1}, "ck_ticket_types_price_cents"),
        ({"price_cents": 100_000_001}, "ck_ticket_types_price_cents"),
        ({"capacity": 0}, "ck_ticket_types_capacity"),
        ({"capacity": 10_001}, "ck_ticket_types_capacity"),
        ({"held": -1}, "ck_ticket_types_stock"),
    ],
)
async def test_ticket_type_bounds(
    app_db: AsyncConnection, values: dict[str, int], constraint: str
) -> None:
    event = await _event(app_db, await _user(app_db))
    with pytest.raises(sqlalchemy.exc.IntegrityError, match=constraint):
        await _ticket_type(app_db, event, **values)


async def test_s05_one_held_reservation_per_buyer_and_event(app_db: AsyncConnection) -> None:
    buyer = await _user(app_db)
    event = await _event(app_db, buyer)
    first = await _reservation(app_db, buyer, event)
    await app_db.execute(
        update(ReservationRow).where(ReservationRow.id == first).values(status="EXPIRED")
    )
    await _reservation(app_db, buyer, event)  # an ended hold does not count
    with pytest.raises(sqlalchemy.exc.IntegrityError, match="uq_reservations_buyer_event_held"):
        await _reservation(app_db, buyer, event)


async def test_events_refuse_a_sale_that_opens_after_the_start(app_db: AsyncConnection) -> None:
    event = await _event(app_db, await _user(app_db))
    with pytest.raises(sqlalchemy.exc.IntegrityError, match="ck_events_on_sale_before_start"):
        await app_db.execute(
            update(EventRow)
            .where(EventRow.id == event)
            .values(on_sale_at=STARTS_AT + timedelta(hours=1))
        )


@pytest.mark.parametrize(
    ("changes", "constraint"),
    [
        ({"auth_subject": "other"}, "uq_users_issuer_identity"),
        ({"identity_hash": "f" * 64}, "uq_users_auth_issuer_auth_subject"),
        ({"auth_issuer": "urn:other"}, "uq_users_email"),
    ],
)
async def test_s22_s28_user_uniqueness(
    app_db: AsyncConnection, changes: dict[str, str], constraint: str
) -> None:
    base = {
        "auth_issuer": "urn:test",
        "auth_subject": "subject-1",
        "email": "ana@example.com",
        "identity_hash": "a" * 64,
    }
    await app_db.execute(insert(UserRow).values(id=new_id(), **base))
    second = {**base, "email": "other@example.com", **changes}
    if constraint == "uq_users_email":
        second["email"] = base["email"]
    with pytest.raises(sqlalchemy.exc.IntegrityError, match=constraint):
        await app_db.execute(insert(UserRow).values(id=new_id(), **second))


async def _payment(db: AsyncConnection, reservation: uuid.UUID, **values: Any) -> uuid.UUID:
    payment_id = new_id()
    row = {"status": "PENDING", "amount_cents": 1000, "currency": "ARS", **values}
    await db.execute(
        insert(PaymentRow).values(
            id=payment_id, reservation_id=reservation, provider_ref=new_id(), **row
        )
    )
    return payment_id


async def test_one_pending_payment_per_reservation(app_db: AsyncConnection) -> None:
    buyer = await _user(app_db)
    reservation = await _reservation(app_db, buyer, await _event(app_db, buyer))
    first = await _payment(app_db, reservation)
    rejected = {"status": "REJECTED", **DECIDED}
    await app_db.execute(update(PaymentRow).where(PaymentRow.id == first).values(rejected))
    await _payment(app_db, reservation)  # a rejected payment does not block a new checkout
    with pytest.raises(sqlalchemy.exc.IntegrityError, match="uq_payments_reservation_pending"):
        await _payment(app_db, reservation)


DECIDED = {
    "raw_payload": {"status": "approved"},
    "decided_at": STARTS_AT,
    "payment_fingerprint": "c" * 64,
}


def _without(*names: str) -> dict[str, Any]:
    """A PENDING payment due for its sweep whose decision lost these fields."""
    return {k: v for k, v in DECIDED.items() if k not in names} | {"recover_at": STARTS_AT}


@pytest.mark.parametrize(
    "values",
    [
        {},
        {**DECIDED, "recover_at": STARTS_AT},
        {"status": "APPROVED", **DECIDED},
        {"status": "REJECTED", **DECIDED},
        {"status": "REFUNDED", "refund_reason": "limit_exceeded", **DECIDED},
    ],
)
async def test_the_payments_the_code_writes_are_accepted(
    app_db: AsyncConnection, values: dict[str, Any]
) -> None:
    buyer = await _user(app_db)
    await _payment(app_db, await _reservation(app_db, buyer, await _event(app_db, buyer)), **values)


@pytest.mark.parametrize(
    "outcome",
    [
        {"status": "APPROVED"},
        {"status": "REJECTED"},
        {"status": "REFUNDED", "refund_reason": "limit_exceeded"},
    ],
)
async def test_a_payment_goes_from_checkout_to_its_end(
    app_db: AsyncConnection, outcome: dict[str, str]
) -> None:
    # The statements of F2: checkout, store, process. A finished payment keeps its recovery date.
    buyer = await _user(app_db)
    payment = await _payment(app_db, await _reservation(app_db, buyer, await _event(app_db, buyer)))
    for values in ({**DECIDED, "recover_at": STARTS_AT}, outcome):
        await app_db.execute(update(PaymentRow).where(PaymentRow.id == payment).values(values))


@pytest.mark.parametrize(
    ("values", "constraint"),
    [
        ({"status": "REFUNDED", **DECIDED}, "ck_payments_refunded_has_reason"),
        (
            {"status": "APPROVED", "refund_reason": "limit_exceeded", **DECIDED},
            "ck_payments_refunded_has_reason",
        ),
        (
            {"status": "REFUNDED", "refund_reason": "changed_mind", **DECIDED},
            "ck_payments_refund_reason",
        ),
        (_without("raw_payload"), "ck_payments_decision_is_complete"),
        (_without("decided_at"), "ck_payments_decision_is_complete"),
        (_without("payment_fingerprint"), "ck_payments_decision_is_complete"),
        (_without("decided_at", "payment_fingerprint"), "ck_payments_decision_is_complete"),
        (_without("raw_payload", "payment_fingerprint"), "ck_payments_decision_is_complete"),
        (_without("raw_payload", "decided_at"), "ck_payments_decision_is_complete"),
        ({"status": "APPROVED"}, "ck_payments_final_has_decision"),
        ({"status": "REJECTED"}, "ck_payments_final_has_decision"),
        (
            {"status": "REFUNDED", "refund_reason": "limit_exceeded"},
            "ck_payments_final_has_decision",
        ),
        (DECIDED, "ck_payments_unapplied_has_recover_at"),
    ],
)
async def test_a_payment_the_code_cannot_explain_is_refused(
    app_db: AsyncConnection, values: dict[str, Any], constraint: str
) -> None:
    buyer = await _user(app_db)
    reservation = await _reservation(app_db, buyer, await _event(app_db, buyer))
    with pytest.raises(sqlalchemy.exc.IntegrityError, match=constraint):
        await _payment(app_db, reservation, **values)


async def _ticket(db: AsyncConnection, **values: Any) -> uuid.UUID:
    buyer = await _user(db)
    event = await _event(db, buyer)
    ticket_id = new_id()
    await db.execute(
        insert(TicketRow).values(
            id=ticket_id,
            reservation_id=await _reservation(db, buyer, event),
            ticket_type_id=await _ticket_type(db, event),
            holder_id=buyer,
            jti=new_id(),
            **values,
        )
    )
    return ticket_id


async def test_only_a_ticket_without_its_pdf_needs_a_recovery_date(app_db: AsyncConnection) -> None:
    pending = await _ticket(app_db, status="PENDING_PDF", recover_at=STARTS_AT)
    issued = update(TicketRow).where(TicketRow.id == pending).values(status="ISSUED")
    await app_db.execute(issued)  # it keeps its date
    await _ticket(app_db, status="ISSUED")
    await _ticket(app_db, status="VOID")
    with pytest.raises(sqlalchemy.exc.IntegrityError, match="ck_tickets_pending_has_recover_at"):
        await _ticket(app_db, status="PENDING_PDF")


async def test_the_checks_of_the_models_are_the_migrated_ones(migrated_stack: Stack) -> None:
    """PostgreSQL rewrites each CHECK, so the model's goes through it too. Always rolled back."""
    definition = "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :name"
    engine = create_async_engine(database_url(migrated_stack.settings, migrator=True))
    model: dict[str, str] = {}
    try:
        async with engine.connect() as db:
            rows = await db.execute(
                text(
                    "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint"
                    " WHERE contype = 'c' AND connamespace = 'public'::regnamespace"
                )
            )
            migrated = {name: check for name, check in rows}
            for table in Base.metadata.sorted_tables:
                await db.execute(text(f"CREATE TABLE probe_{table.name} (LIKE {table.name})"))
                for check in table.constraints:
                    if not isinstance(check, CheckConstraint):
                        continue
                    name = str(check.name)
                    await db.execute(
                        text(
                            f"ALTER TABLE probe_{table.name}"
                            f" ADD CONSTRAINT probe_{name} CHECK ({check.sqltext})"
                        )
                    )
                    model[name] = (
                        await db.scalars(text(definition), {"name": f"probe_{name}"})
                    ).one()
            await db.rollback()
    finally:
        await engine.dispose()
    assert model == migrated


# `alembic check` compares neither CHECK constraints nor partial index conditions, so the migrated
# database is asked directly.
@pytest.mark.parametrize(
    ("table", "constraint", "allowed"),
    [
        ("events", "ck_events_status", {"DRAFT", "PUBLISHED", "CANCELLED"}),
        ("reservations", "ck_reservations_status", {"HELD", "CONFIRMED", "EXPIRED", "CANCELLED"}),
        ("payments", "ck_payments_status", {"PENDING", "APPROVED", "REJECTED", "REFUNDED"}),
        ("tickets", "ck_tickets_status", {"PENDING_PDF", "ISSUED", "VOID"}),
        ("payments", "ck_payments_currency", {"ARS"}),
        # From the enum: a new reason without its migration fails here, not on the first refund.
        ("payments", "ck_payments_refund_reason", {reason.value for reason in RefundReason}),
    ],
)
async def test_enumerated_checks(
    app_db: AsyncConnection, table: str, constraint: str, allowed: set[str]
) -> None:
    definition = await app_db.scalar(
        text(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint"
            " WHERE conname = :name AND conrelid = CAST(:table AS regclass)"
        ),
        {"name": constraint, "table": table},
    )
    assert set(re.findall(r"'([A-Za-z_]+)'", definition or "")) == allowed


@pytest.mark.parametrize("quantity", [0, 7])
async def test_item_quantity_bounds(app_db: AsyncConnection, quantity: int) -> None:
    buyer = await _user(app_db)
    event = await _event(app_db, buyer)
    values = {
        "reservation_id": await _reservation(app_db, buyer, event),
        "ticket_type_id": await _ticket_type(app_db, event),
        "unit_price_cents": 1000,
    }
    with pytest.raises(sqlalchemy.exc.IntegrityError, match="ck_reservation_items_quantity"):
        await app_db.execute(insert(ReservationItemRow).values(quantity=quantity, **values))


async def test_partial_index_conditions(app_db: AsyncConnection) -> None:
    rows = await app_db.execute(
        text("SELECT indexname, indexdef FROM pg_indexes WHERE indexdef LIKE '% WHERE %'")
    )
    conditions = {name: definition.split(" WHERE ")[1] for name, definition in rows}
    assert set(conditions) == {
        "uq_reservations_buyer_event_held",
        "uq_payments_reservation_pending",
        "ix_outbox_events_unpublished",
        "ix_payments_recover_at",
        "ix_tickets_recover_at",
    }
    assert "'HELD'" in conditions["uq_reservations_buyer_event_held"]
    assert "'PENDING'" in conditions["uq_payments_reservation_pending"]
    assert "published_at IS NULL" in conditions["ix_outbox_events_unpublished"]
    assert "'PENDING'" in conditions["ix_payments_recover_at"]
    assert "'PENDING_PDF'" in conditions["ix_tickets_recover_at"]


async def test_server_defaults(app_db: AsyncConnection) -> None:
    event = await _event(app_db, await _user(app_db))
    ticket_type = await _ticket_type(app_db, event)
    row = (await app_db.execute(select(EventRow.__table__).where(EventRow.id == event))).one()
    assert (row.status, row.version, row.on_sale_at) == ("DRAFT", 1, None)
    assert (row.queue_enabled, row.admission_rate_per_min, row.prequeue_minutes) == (False, 60, 30)
    stock = await app_db.execute(
        select(TicketTypeRow.sold, TicketTypeRow.held).where(TicketTypeRow.id == ticket_type)
    )
    assert tuple(stock.one()) == (0, 0)
    buyer = await _user(app_db)
    reservation = await _reservation(app_db, buyer, event)
    payment = await _payment(app_db, reservation)
    ticket = await _ticket(app_db, status="PENDING_PDF", recover_at=STARTS_AT)
    for row_type, row_id in ((PaymentRow, payment), (TicketRow, ticket)):
        attempts = select(row_type.recovery_attempts).where(row_type.id == row_id)
        assert await app_db.scalar(attempts) == 0


async def test_an_outbox_event_needs_a_payload(app_db: AsyncConnection) -> None:
    with pytest.raises(sqlalchemy.exc.IntegrityError, match="payload"):
        await app_db.execute(
            insert(OutboxEventRow).values(id=new_id(), type="EventUpdated", payload=None)
        )
