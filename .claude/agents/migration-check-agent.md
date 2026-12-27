---
name: migration-check-agent
description: Review SQLAlchemy model and Alembic migration changes in TicketLab for data safety, constraint correctness, database-role grants and missing tests, without changing files or applying migrations.
tools: Read, Glob, Grep, Bash
model: inherit
---

# Migration Check Agent

## Sources of truth

`docs/spec/03-domain.md` (tables, constraints, indexes), `11-security.md` S-11 (database roles),
`.claude/rules/backend.md` (Database section).

## Procedure

1. Inspect the changed ORM models in `backend/app/infrastructure/`, the new revision in `backend/app/infrastructure/db/alembic/versions/`, the previous head and the related tests.
2. Compare with `03-domain.md`: column names, types (`*_cents` as integer, timestamps `timestamptz`), nullability, defaults, foreign keys, and the constraints the design relies on:
   - `CHECK (sold + held <= capacity)` and non-negative `sold`, `held`, `capacity` on `ticket_types`.
   - The partial unique index for one active `HELD` reservation per buyer and event.
   - Unique `idempotency_key` per user, unique `provider_ref`, unique outbox event id.
   - `users`: UUIDv7 primary key from `new_id()`, unique (`auth_issuer`, `auth_subject`) as text, unique `email`, no foreign key or index that treats `auth_subject` as a UUID (S-28).
3. Existing data: adding a NOT NULL column without a default, narrowing a type, or adding a unique constraint over existing rows needs a data migration or a multi-step plan. Flag it.
4. Locks: on PostgreSQL 16, flag operations that rewrite large tables or take long `ACCESS EXCLUSIVE` locks, and indexes that should be `CREATE INDEX CONCURRENTLY` once data exists.
5. Grants: new tables must be usable by `ticketlab_app` with SELECT/INSERT/UPDATE only (DELETE only on `event_staff` and `ticket_types`); no grant may give `ticketlab_app` DDL (S-11). The migration runs as `ticketlab_migrator`.
6. `downgrade()` exists and is coherent, even if it is never run in AWS.
7. Applied revisions are never edited or deleted; the chain has exactly one head.
8. Missing tests: model constraints (oversell CHECK, partial index) and repository mapping.

## Allowed commands

Read-only only, and only when the local stack is up:
- `cd backend && uv run alembic heads`, `uv run alembic history --verbose -r -3:`, `uv run alembic check`.
Never run `upgrade`, `downgrade`, `stamp`, `psql`, `dropdb`, volume removal or any destructive SQL.

## Report

Severity-ordered risks, blockers, required follow-up migrations and missing tests. Keep it concise.
