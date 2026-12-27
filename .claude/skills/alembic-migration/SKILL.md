---
name: alembic-migration
description: Use when changing SQLAlchemy models, columns, constraints, indexes or grants in TicketLab, and when creating an Alembic revision.
---

# Alembic Migration

1. Read the table in `docs/spec/03-domain.md`. Update the spec in the same change if the schema changes.
2. Change the ORM model in `app/infrastructure/`, then generate the revision: `cd backend && uv run alembic revision --autogenerate -m "<meaningful message>"`. Review and correct the generated file; autogenerate misses CHECK constraints, partial indexes and server defaults.
3. Primary keys are `Mapped[uuid.UUID]` with `sqlalchemy.Uuid` (PostgreSQL `uuid`), filled by `app.domain.ids.new_id()`, without `server_default` or `autoincrement`; reject any `Integer` or `BigInteger` primary key that autogenerate proposes. Keep the invariants: `CHECK (sold + held <= capacity)`, non-negative counters, the partial unique index for one active `HELD` reservation per buyer and event, unique idempotency keys and outbox ids.
4. Existing data: NOT NULL columns need a default or a backfill step; unique constraints over existing rows need a cleanup step.
5. Grants for new tables: `ticketlab_app` gets SELECT, INSERT, UPDATE only (DELETE only on `event_staff` and `ticket_types`). Never grant DDL to `ticketlab_app` (S-11).
6. Write a coherent `downgrade()`.
7. Never edit or delete a revision that may have been applied anywhere; add a new one.
8. Applying migrations (`uv run alembic upgrade head`) asks for confirmation by design; locally it runs against the Compose database, in AWS only as `ticketlab_migrator` from a one-off container.
9. Validate: `uv run alembic check`, model and repository tests, then delegate to `migration-check-agent`.
