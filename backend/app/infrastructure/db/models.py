"""ORM models: the ten MVP tables of docs/spec/03-domain.md.

Primary keys are UUIDv7 from app.domain.ids.new_id(), never a server default. Constraints that
repositories map to domain errors (15-errors.md, principle 6) are named explicitly and pinned by
tests/unit/test_model_constraints.py. No foreign key cascades: the database refuses to delete a
referenced row.
"""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    CHAR,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.events import EventStatus
from app.domain.ids import new_id
from app.domain.payments import CURRENCY, PaymentStatus, RefundReason
from app.domain.reservations import ReservationStatus
from app.domain.tickets import TicketStatus
from app.infrastructure.db.base import Base

_TIMESTAMPTZ = DateTime(timezone=True)
_STATUS = String(16)


def _one_of(column: str, values: type[StrEnum]) -> str:
    # Constant SQL built from our own enums, never from input.
    return f"{column} IN ({', '.join(repr(member.value) for member in values)})"


class UserRow(Base):
    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("auth_issuer", "auth_subject", name="uq_users_auth_issuer_auth_subject"),
        UniqueConstraint("email", name="uq_users_email"),
        UniqueConstraint("auth_issuer", "identity_hash", name="uq_users_issuer_identity"),
        # The purchase limit looks an identity up whatever its issuer (F1 step 7.3, S-22).
        Index("ix_users_identity_hash", "identity_hash"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    # S-28: opaque text exactly as received; never a key, a foreign key or a log field.
    auth_issuer: Mapped[str] = mapped_column(String(255))
    auth_subject: Mapped[str] = mapped_column(String(255))
    email: Mapped[str] = mapped_column(String(254))
    identity_hash: Mapped[str] = mapped_column(CHAR(64))
    created_at: Mapped[datetime] = mapped_column(_TIMESTAMPTZ, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        _TIMESTAMPTZ, server_default=func.now(), onupdate=func.now()
    )


class EventRow(Base):
    __tablename__ = "events"
    __table_args__ = (
        CheckConstraint(_one_of("status", EventStatus), name="status"),
        CheckConstraint(
            "on_sale_at IS NULL OR on_sale_at < starts_at", name="on_sale_before_start"
        ),
        Index("ix_events_status_starts_at", "status", "starts_at"),
        Index("ix_events_organizer_id", "organizer_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    organizer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    title: Mapped[str] = mapped_column(String(120))
    description: Mapped[str] = mapped_column(String(4000))
    city: Mapped[str] = mapped_column(String(80))
    venue: Mapped[str] = mapped_column(String(120))
    starts_at: Mapped[datetime] = mapped_column(_TIMESTAMPTZ)
    status: Mapped[str] = mapped_column(_STATUS, server_default=EventStatus.DRAFT.value)
    poster_key: Mapped[str | None] = mapped_column(Text)
    version: Mapped[int] = mapped_column(server_default=text("1"))
    on_sale_at: Mapped[datetime | None] = mapped_column(_TIMESTAMPTZ)
    # Waiting room (iteration 2); they stay at their defaults in the MVP.
    queue_enabled: Mapped[bool] = mapped_column(server_default=text("false"))
    admission_rate_per_min: Mapped[int] = mapped_column(server_default=text("60"))
    prequeue_minutes: Mapped[int] = mapped_column(server_default=text("30"))
    created_at: Mapped[datetime] = mapped_column(_TIMESTAMPTZ, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        _TIMESTAMPTZ, server_default=func.now(), onupdate=func.now()
    )


class TicketTypeRow(Base):
    __tablename__ = "ticket_types"
    __table_args__ = (
        CheckConstraint("price_cents BETWEEN 0 AND 100000000", name="price_cents"),
        CheckConstraint("capacity BETWEEN 1 AND 10000", name="capacity"),
        # The last barrier against overselling (F1).
        CheckConstraint("sold >= 0 AND held >= 0 AND sold + held <= capacity", name="stock"),
        Index("ix_ticket_types_event_id", "event_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    event_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("events.id"))
    name: Mapped[str] = mapped_column(String(80))
    price_cents: Mapped[int]
    capacity: Mapped[int]
    sold: Mapped[int] = mapped_column(server_default=text("0"))
    held: Mapped[int] = mapped_column(server_default=text("0"))


class ReservationRow(Base):
    __tablename__ = "reservations"
    __table_args__ = (
        CheckConstraint(_one_of("status", ReservationStatus), name="status"),
        UniqueConstraint(
            "buyer_id", "idempotency_key", name="uq_reservations_buyer_idempotency_key"
        ),
        # Business rule 8: one active reservation per buyer and event (S-05).
        Index(
            "uq_reservations_buyer_event_held",
            "buyer_id",
            "event_id",
            unique=True,
            postgresql_where=text("status = 'HELD'"),
        ),
        Index("ix_reservations_status_expires_at", "status", "expires_at"),
        Index("ix_reservations_event_id", "event_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    buyer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    event_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("events.id"))
    status: Mapped[str] = mapped_column(_STATUS)
    expires_at: Mapped[datetime] = mapped_column(_TIMESTAMPTZ)
    total_cents: Mapped[int]
    idempotency_key: Mapped[str] = mapped_column(String(64))
    idempotency_fingerprint: Mapped[str] = mapped_column(CHAR(64))
    created_at: Mapped[datetime] = mapped_column(_TIMESTAMPTZ, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        _TIMESTAMPTZ, server_default=func.now(), onupdate=func.now()
    )


class ReservationItemRow(Base):
    __tablename__ = "reservation_items"
    __table_args__ = (CheckConstraint("quantity BETWEEN 1 AND 6", name="quantity"),)

    reservation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("reservations.id"), primary_key=True
    )
    ticket_type_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("ticket_types.id"), primary_key=True
    )
    quantity: Mapped[int]
    unit_price_cents: Mapped[int]


class PaymentRow(Base):
    __tablename__ = "payments"
    __table_args__ = (
        CheckConstraint(_one_of("status", PaymentStatus), name="status"),
        CheckConstraint(f"currency = '{CURRENCY}'", name="currency"),
        CheckConstraint(_one_of("refund_reason", RefundReason), name="refund_reason"),
        CheckConstraint(
            "(status = 'REFUNDED') = (refund_reason IS NOT NULL)", name="refunded_has_reason"
        ),
        CheckConstraint(
            "num_nulls(raw_payload, decided_at, payment_fingerprint) IN (0, 3)",
            name="decision_is_complete",
        ),
        CheckConstraint("status = 'PENDING' OR raw_payload IS NOT NULL", name="final_has_decision"),
        # Without the date the sweep would never find a paid order (ADR 0019).
        CheckConstraint(
            "status <> 'PENDING' OR raw_payload IS NULL OR recover_at IS NOT NULL",
            name="unapplied_has_recover_at",
        ),
        UniqueConstraint("provider_ref", name="uq_payments_provider_ref"),
        # Checkout is idempotent: one PENDING payment per reservation (F2).
        Index(
            "uq_payments_reservation_pending",
            "reservation_id",
            unique=True,
            postgresql_where=text("status = 'PENDING'"),
        ),
        Index("ix_payments_payment_fingerprint", "payment_fingerprint"),
        # The payment sweep reads only what is still unfinished (ADR 0019).
        Index(
            "ix_payments_recover_at",
            "recover_at",
            postgresql_where=text("status = 'PENDING'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    reservation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("reservations.id"))
    provider_ref: Mapped[uuid.UUID] = mapped_column(Uuid)
    status: Mapped[str] = mapped_column(_STATUS)
    amount_cents: Mapped[int]
    currency: Mapped[str] = mapped_column(CHAR(3))
    payment_fingerprint: Mapped[str | None] = mapped_column(String(64))
    # Never returned by the API and never logged (S-09, S-26).
    raw_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    # Written with raw_payload: when the decision arrived. updated_at says when it was applied.
    decided_at: Mapped[datetime | None] = mapped_column(_TIMESTAMPTZ)
    refund_reason: Mapped[str | None] = mapped_column(String(32))
    recover_at: Mapped[datetime | None] = mapped_column(_TIMESTAMPTZ)
    recovery_attempts: Mapped[int] = mapped_column(server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(_TIMESTAMPTZ, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        _TIMESTAMPTZ, server_default=func.now(), onupdate=func.now()
    )


class TicketRow(Base):
    __tablename__ = "tickets"
    __table_args__ = (
        CheckConstraint(_one_of("status", TicketStatus), name="status"),
        CheckConstraint(
            "status <> 'PENDING_PDF' OR recover_at IS NOT NULL", name="pending_has_recover_at"
        ),
        UniqueConstraint("jti", name="uq_tickets_jti"),
        Index("ix_tickets_holder_id", "holder_id"),
        # The ticket sweep reads only what is still unfinished (ADR 0019).
        Index(
            "ix_tickets_recover_at",
            "recover_at",
            postgresql_where=text("status = 'PENDING_PDF'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    reservation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("reservations.id"))
    ticket_type_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("ticket_types.id"))
    holder_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    # Never returned by the API and never logged (S-09, S-26).
    jti: Mapped[uuid.UUID] = mapped_column(Uuid)
    pdf_key: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(_STATUS)
    issued_at: Mapped[datetime | None] = mapped_column(_TIMESTAMPTZ)
    recover_at: Mapped[datetime | None] = mapped_column(_TIMESTAMPTZ)
    recovery_attempts: Mapped[int] = mapped_column(server_default=text("0"))


class EventStaffRow(Base):
    __tablename__ = "event_staff"
    # Looked up by email alone (F0 step 5, F6 step 4); the primary key starts with event_id.
    __table_args__ = (Index("ix_event_staff_email_normalized", "email_normalized"),)

    event_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("events.id"), primary_key=True)
    email_normalized: Mapped[str] = mapped_column(String(254), primary_key=True)
    staff_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    granted_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(_TIMESTAMPTZ, server_default=func.now())
    # Set once the door_access item is written (F6).
    synced_at: Mapped[datetime | None] = mapped_column(_TIMESTAMPTZ)


class OutboxEventRow(Base):
    __tablename__ = "outbox_events"
    __table_args__ = (
        Index(
            "ix_outbox_events_unpublished",
            "created_at",
            postgresql_where=text("published_at IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    type: Mapped[str] = mapped_column(String(64))
    # none_as_null: a missing payload is refused by NOT NULL instead of stored as JSON null.
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB(none_as_null=True))
    correlation_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_at: Mapped[datetime] = mapped_column(_TIMESTAMPTZ, server_default=func.now())
    published_at: Mapped[datetime | None] = mapped_column(_TIMESTAMPTZ)
    attempts: Mapped[int] = mapped_column(server_default=text("0"))


class ProcessedTaskRow(Base):
    __tablename__ = "processed_tasks"

    task_key: Mapped[str] = mapped_column(String(255), primary_key=True)
    processed_at: Mapped[datetime] = mapped_column(_TIMESTAMPTZ, server_default=func.now())
