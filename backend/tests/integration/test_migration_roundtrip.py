"""upgrade -> downgrade -> upgrade, only ever in its own throwaway container.

The container is created here and destroyed at the end; the settings come from its mapped port, so
the downgrade can never reach the compose database or the shared test stack.
"""

import asyncio
import secrets
from collections.abc import Iterator

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import LogMessageWaitStrategy

from app.infrastructure.db.base import Base
from app.infrastructure.db.engine import database_url
from app.infrastructure.settings import Settings
from tests.factories import make_settings
from tests.integration.alembic_cli import run_alembic
from tests.integration.conftest import (
    REPO_DIR,
    _retry,
    _select_one,
    compose_images,
    docker_unavailable_reason,
)
from tests.ryuk import start_ryuk

SCHEMA = """
SELECT 'column', table_name || '.' || column_name || ' ' || data_type || ' ' || is_nullable
       || ' ' || coalesce(column_default, '') || ' ' || coalesce(character_maximum_length, 0)
  FROM information_schema.columns WHERE table_schema = 'public' AND table_name <> 'alembic_version'
UNION ALL SELECT 'index', indexdef FROM pg_indexes
  WHERE schemaname = 'public' AND tablename <> 'alembic_version'
UNION ALL SELECT 'constraint', conrelid::regclass || ' ' || conname || ' '
       || pg_get_constraintdef(oid) FROM pg_constraint
  WHERE connamespace = 'public'::regnamespace AND conrelid <> 'alembic_version'::regclass
UNION ALL SELECT 'grant', table_name || ' ' || privilege_type
  FROM information_schema.role_table_grants WHERE grantee = 'ticketlab_app'
"""


@pytest.fixture
def throwaway() -> Iterator[Settings]:
    reason = docker_unavailable_reason()
    if reason is not None:
        pytest.skip(reason)
    app_password, migrator_password = secrets.token_hex(16), secrets.token_hex(16)
    postgres = (
        DockerContainer(compose_images()["postgres"])
        .with_env("POSTGRES_USER", "postgres")
        .with_env("POSTGRES_PASSWORD", secrets.token_hex(16))
        .with_env("POSTGRES_DB", "ticketlab")
        .with_env("TICKETLAB_DB_APP_PASSWORD", app_password)
        .with_env("TICKETLAB_DB_MIGRATOR_PASSWORD", migrator_password)
        .with_volume_mapping(
            str(REPO_DIR / "infra" / "postgres" / "initdb"), "/docker-entrypoint-initdb.d", "ro"
        )
        .with_volume_mapping(str(REPO_DIR / "scripts"), "/ticketlab-scripts", "ro")
        .with_exposed_ports(5432)
        .waiting_for(LogMessageWaitStrategy("init process complete"))
    )
    start_ryuk()
    with postgres:
        settings = make_settings(
            "local",
            db_host=postgres.get_container_host_ip(),
            db_port=int(postgres.get_exposed_port(5432)),
            db_app_password=app_password,
            db_migrator_password=migrator_password,
        )
        _retry(lambda: _select_one(settings), "throwaway PostgreSQL")
        yield settings


def _rows(settings: Settings, sql: str) -> set[tuple[str, ...]]:
    async def query() -> set[tuple[str, ...]]:
        engine = create_async_engine(database_url(settings, migrator=True))
        try:
            async with engine.connect() as connection:
                return {tuple(row) for row in await connection.execute(text(sql))}
        finally:
            await engine.dispose()

    return asyncio.run(query())


def _execute(settings: Settings, *statements: str) -> None:
    async def execute() -> None:
        engine = create_async_engine(database_url(settings, migrator=True))
        try:
            async with engine.begin() as connection:
                for statement in statements:
                    await connection.execute(text(statement))
        finally:
            await engine.dispose()

    asyncio.run(execute())


def _run(settings: Settings, *args: str) -> None:
    result = run_alembic(settings, *args)
    assert result.returncode == 0, result.stderr[-2000:]


def test_the_schema_survives_a_round_trip(throwaway: Settings) -> None:
    _run(throwaway, "upgrade", "head")
    before = _rows(throwaway, SCHEMA)
    assert len(before) > len(Base.metadata.tables)
    _run(throwaway, "downgrade", "base")
    tables = _rows(throwaway, "SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
    assert tables == {("alembic_version",)}
    _run(throwaway, "upgrade", "head")
    assert _rows(throwaway, SCHEMA) == before


BEFORE_DECISIONS = "1238b004c6b3"  # the last revision before payments stored their decision
# Rows as that revision allows them: a payment waiting for its webhook, a ticket waiting for its PDF
# and one that already has it.
ROWS = (
    "INSERT INTO users (id, auth_issuer, auth_subject, email, identity_hash)"
    " VALUES ('00000000-0000-7000-8000-000000000001', 'urn:test', 's', 'a@example.com', 'h')",
    "INSERT INTO events (id, organizer_id, title, description, city, venue, starts_at)"
    " SELECT id, id, 't', 'd', 'c', 'v', '2030-01-01T21:00:00Z' FROM users",
    "INSERT INTO ticket_types (id, event_id, name, price_cents, capacity)"
    " SELECT id, id, 'General', 1000, 10 FROM events",
    "INSERT INTO reservations (id, buyer_id, event_id, status, expires_at, total_cents,"
    " idempotency_key, idempotency_fingerprint)"
    " SELECT id, id, id, 'CONFIRMED', starts_at, 1000, 'k', 'f' FROM events",
    "INSERT INTO payments (id, reservation_id, provider_ref, status, amount_cents, currency)"
    " SELECT id, id, id, 'PENDING', 1000, 'ARS' FROM reservations",
    "INSERT INTO tickets (id, reservation_id, ticket_type_id, holder_id, jti, status)"
    " SELECT id, id, id, id, id, 'PENDING_PDF' FROM reservations",
    "INSERT INTO tickets (id, reservation_id, ticket_type_id, holder_id, jti, status)"
    " SELECT gen_random_uuid(), id, id, id, gen_random_uuid(), 'ISSUED' FROM reservations",
)


def test_payment_decisions_keep_the_existing_rows(throwaway: Settings) -> None:
    _run(throwaway, "upgrade", BEFORE_DECISIONS)
    before = _rows(throwaway, SCHEMA)
    _execute(throwaway, *ROWS)
    _run(throwaway, "upgrade", "head")
    payments = (
        "SELECT status, amount_cents, recovery_attempts, recover_at, decided_at, refund_reason"
        " FROM payments"
    )
    assert _rows(throwaway, payments) == {("PENDING", 1000, 0, None, None, None)}
    # Only the ticket without its PDF is due, and at once: its task may have been lost.
    tickets = (
        "SELECT status, recovery_attempts,"
        " recover_at BETWEEN now() - interval '5 minutes' AND now() FROM tickets"
    )
    upgraded = {("PENDING_PDF", 0, True), ("ISSUED", 0, None)}
    assert _rows(throwaway, tickets) == upgraded
    _run(throwaway, "downgrade", BEFORE_DECISIONS)
    assert _rows(throwaway, SCHEMA) == before
    assert _rows(throwaway, "SELECT status FROM payments") == {("PENDING",)}
    # The downgrade lost the ticket's date; the next upgrade gives it a new one.
    _run(throwaway, "upgrade", "head")
    assert _rows(throwaway, tickets) == upgraded


def test_a_decided_payment_that_lost_its_date_stops_the_upgrade(throwaway: Settings) -> None:
    _run(throwaway, "upgrade", BEFORE_DECISIONS)
    _execute(throwaway, *ROWS)
    _run(throwaway, "upgrade", "head")
    _execute(
        throwaway,
        "UPDATE payments SET status = 'REFUNDED', refund_reason = 'limit_exceeded',"
        " raw_payload = '{}', decided_at = now(), payment_fingerprint = 'c'",
    )
    _run(throwaway, "downgrade", BEFORE_DECISIONS)
    before = _rows(throwaway, SCHEMA)

    def refused_by(constraint: str) -> None:
        result = run_alembic(throwaway, "upgrade", "head")
        assert result.returncode != 0
        assert f'"{constraint}" of relation "payments" is violated' in result.stderr
        assert _rows(throwaway, SCHEMA) == before  # nothing was applied
        version = _rows(throwaway, "SELECT version_num FROM alembic_version")
        assert version == {(BEFORE_DECISIONS,)}

    refused_by("ck_payments_refunded_has_reason")
    # Also while it waits to be applied: a paid order the sweep would no longer find.
    for status in ("REJECTED", "PENDING"):
        _execute(throwaway, f"UPDATE payments SET status = '{status}'")
        refused_by("ck_payments_decision_is_complete")
