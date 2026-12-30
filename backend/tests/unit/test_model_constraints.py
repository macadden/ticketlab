"""Pins the constraint names repositories map to domain errors (15-errors.md, principle 6)."""

import uuid

import pytest
from sqlalchemy import Index, UniqueConstraint, Uuid

from app.infrastructure.db import models
from app.infrastructure.db.base import Base

# Renaming one of these silently turns a domain error into a 500: change both places together.
MAPPED_UNIQUES = {
    "uq_reservations_buyer_event_held": ("reservations", ("buyer_id", "event_id")),
    "uq_reservations_buyer_idempotency_key": ("reservations", ("buyer_id", "idempotency_key")),
    "uq_users_auth_issuer_auth_subject": ("users", ("auth_issuer", "auth_subject")),
    "uq_users_email": ("users", ("email",)),
    "uq_users_issuer_identity": ("users", ("auth_issuer", "identity_hash")),
    "uq_payments_reservation_pending": ("payments", ("reservation_id",)),
    "uq_payments_provider_ref": ("payments", ("provider_ref",)),
    "uq_tickets_jti": ("tickets", ("jti",)),
}
PARTIAL = {
    "uq_reservations_buyer_event_held": "status = 'HELD'",
    "uq_payments_reservation_pending": "status = 'PENDING'",
    "ix_payments_recover_at": "status = 'PENDING'",
    "ix_tickets_recover_at": "status = 'PENDING_PDF'",
}
MVP_TABLES = {
    "users",
    "events",
    "ticket_types",
    "reservations",
    "reservation_items",
    "payments",
    "tickets",
    "event_staff",
    "outbox_events",
    "processed_tasks",
}


def _uniques() -> dict[str, tuple[str, tuple[str, ...]]]:
    found: dict[str, tuple[str, tuple[str, ...]]] = {}
    for table in Base.metadata.tables.values():
        for item in (*table.constraints, *table.indexes):
            unique = isinstance(item, UniqueConstraint) or (
                isinstance(item, Index) and bool(item.unique)
            )
            if unique:
                found[str(item.name)] = (table.name, tuple(c.name for c in item.columns))
    return found


def test_the_metadata_holds_exactly_the_mvp_tables() -> None:
    assert set(Base.metadata.tables) == MVP_TABLES


def test_every_unique_constraint_has_its_pinned_name() -> None:
    assert _uniques() == MAPPED_UNIQUES


@pytest.mark.parametrize(("name", "where"), sorted(PARTIAL.items()))
def test_partial_indexes_keep_their_condition(name: str, where: str) -> None:
    [index] = [i for t in Base.metadata.tables.values() for i in t.indexes if i.name == name]
    assert str(index.dialect_options["postgresql"]["where"]) == where


def test_uuid_primary_keys_come_from_the_application() -> None:
    for table in Base.metadata.tables.values():
        for column in table.primary_key.columns:
            assert column.server_default is None, f"{table.name}.{column.name}"
            if isinstance(column.type, Uuid) and not column.foreign_keys:
                assert column.default is not None, f"{table.name}.{column.name}"


def test_no_foreign_key_cascades() -> None:
    for table in Base.metadata.tables.values():
        for constraint in table.foreign_key_constraints:
            assert constraint.ondelete is None and constraint.onupdate is None


def test_s28_the_token_subject_is_text_and_never_referenced() -> None:
    subject = models.UserRow.__table__.c.auth_subject
    assert subject.type.python_type is str
    assert subject.type.python_type is not uuid.UUID
    targets = {fk.target_fullname for t in Base.metadata.tables.values() for fk in t.foreign_keys}
    assert not targets & {"users.auth_subject", "users.auth_issuer", "users.email"}


def test_lookup_indexes() -> None:
    plain = {
        str(index.name): (table.name, tuple(c.name for c in index.columns))
        for table in Base.metadata.tables.values()
        for index in table.indexes
        if not index.unique
    }
    assert plain == {
        "ix_users_identity_hash": ("users", ("identity_hash",)),
        "ix_events_status_starts_at": ("events", ("status", "starts_at")),
        "ix_events_organizer_id": ("events", ("organizer_id",)),
        "ix_ticket_types_event_id": ("ticket_types", ("event_id",)),
        "ix_reservations_status_expires_at": ("reservations", ("status", "expires_at")),
        "ix_reservations_event_id": ("reservations", ("event_id",)),
        "ix_payments_payment_fingerprint": ("payments", ("payment_fingerprint",)),
        "ix_payments_recover_at": ("payments", ("recover_at",)),
        "ix_tickets_holder_id": ("tickets", ("holder_id",)),
        "ix_tickets_recover_at": ("tickets", ("recover_at",)),
        "ix_event_staff_email_normalized": ("event_staff", ("email_normalized",)),
        "ix_outbox_events_unpublished": ("outbox_events", ("created_at",)),
    }
