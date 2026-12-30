---
paths:
  - "backend/**"
---

# Backend rules (FastAPI + Celery)

Spec: `docs/spec/02-architecture.md`, `03-domain.md`, `04-flows.md`, `05-async.md`, `06-api.md`, `10-design.md`, `11-security.md`, `12-bot-defense.md`.

## Environment

- Python 3.14, patch pinned in `backend/.python-version` (at or above the CPython floor in `docs/spec/13-runtime.md`); `requires-python = ">=3.14,<3.15"` in `pyproject.toml`.
- `uv` owns the virtual environment (`backend/.venv`). Bootstrap with `cd backend && uv sync`.
- Add dependencies with `uv add` / `uv add --dev`; never edit `uv.lock` by hand, never use pip.
- Run tools through `uv run` (`uv run uvicorn app.main:create_app --factory --reload`, `uv run pytest`, `uv run celery -A app.worker.celery_app worker -Q default` on Linux; on a Mac run workers through compose, R-05 note in `docs/spec/13-runtime.md`).
- Docker images install dependencies with `uv sync --frozen --no-dev` from the committed lock file.

## Python 3.14 compatibility (risk register in `docs/spec/13-runtime.md`)

- Version floors: `celery>=5.7.0`, `pydantic>=2.14.2`, `asyncpg>=0.31`. Never pin FastAPI, Pydantic, SQLAlchemy, Celery or kombu to a release older than the floor or one whose wheels or classifiers predate 3.14 (R-01, R-03).
- Annotations are evaluated lazily (PEP 649). Do not add `from __future__ import annotations`. Any type used in a Pydantic model, a FastAPI signature, a SQLAlchemy `Mapped[...]` or a Celery task signature must be importable at runtime, never only under `if TYPE_CHECKING:` (R-01, R-03).
- Pydantic models, ORM models and Celery tasks are defined at module level, never inside functions, closures or other classes (R-02).
- Do not use `ProcessPoolExecutor` or `multiprocessing` in `app/`; if one is ever needed, pass an explicit `mp_context` and record why in an ADR. Celery's prefork pool (billiard) is the only process pool (R-05).
- Guard tests live in `tests/runtime/`, carry `@pytest.mark.runtime` and are protected like the security tests.

## Identifiers

- Every primary key, `users.id` included, is a UUIDv7 created in the application by `app/domain/ids.py::new_id()`, which wraps the standard library `uuid.uuid7()`. Never call `uuid4()` or `uuid7()` directly elsewhere, and never add a third-party UUID library.
- The token's `iss` and `sub` live only in `users.auth_issuer` and `users.auth_subject` (opaque, case-sensitive text, unique together, at most 255 characters). Never parse them as UUIDs, never use them as keys or foreign keys, never return them in responses, never log them in clear (`subject_hash` only), and never link two accounts by email (S-28, ADR 0010).
- `get_current_user` turns the `Principal` from `TokenVerifier` into the caller's `users.id` (resolve, or provision on first sight, as in F0 of `docs/spec/04-flows.md`); services, repositories, tasks, outbox payloads, Redis keys and DynamoDB `notifications` only ever see `users.id`. The one exception is `door_access`, whose sort key is the staff member's `auth_subject` because the `checkin` Lambda only sees the token.
- Locally, `app/adapters/local/dev_tokens.py::dev_subject(email)` returns `str(uuid.uuid5(DEV_SUBJECT_NAMESPACE, email))` with the email lower-cased and NFC-normalised (not the S-22 canonical form); it is the only `uuid5` call in the repository and `AwsInfrastructure` never imports it (`06-api.md`).
- IDs are typed `uuid.UUID` in entities, schemas, path parameters and task arguments; never `int` or `str`. No autoincrement columns and no server-side defaults for primary keys.
- An ID is not a secret and never authorises anything: UUIDv7 embeds its creation time and can leak through logs or shared links. Ownership or assignment is always checked.

## Layout and layering

- `app/api/v1/` routers → `app/services/` use cases → `app/domain/` entities and rules.
- `app/ports/` defines `typing.Protocol` interfaces; `app/adapters/local/` and `app/adapters/aws/` implement them; `app/infrastructure/` holds ORM models, Alembic, the Redis client and settings.
- Routers stay thin: parse input, call one service, map the result to a response schema. No business logic and no SQL in routers.
- Domain entities are plain dataclasses whose methods enforce rules (`Reservation.confirm()`, `Reservation.expire()`) through a transitions table. They raise domain exceptions that declare `code` and `http_status`; `app/api/errors.py` has one generic handler (no `if/elif`). An illegal `Payment` transition can only be a bug, so it raises `RuntimeError` (`15-errors.md`).
- Repositories map ORM rows to entities explicitly; the domain never imports SQLAlchemy.
- Composition root: `app/infrastructure/container.py` (shared base and `build_infrastructure`) with `LocalInfrastructure` in `local_infrastructure.py` and `AwsInfrastructure` in `aws_infrastructure.py` (Abstract Factory); each family module is imported only for its runtime, so an `aws` process never loads `app.adapters.local`. Resources are created in the FastAPI `lifespan` and injected with `Depends`; no module-level singletons.
- A transaction that writes goes through `audited_change` (`app/services/changes.py`), with its events declared next to the write by one `change.stores(first, *others)`: at least one success, written out and never as `*list`. A use case that opens a plain transaction is listed with its reason in `tests/unit/test_audited_transactions.py`.
- Ports are per consumer (`EventReader`, `EventSearch`, `NotificationReader`, `DoorAccessRegistry`); do not merge read and write sides that live in different processes.

## FastAPI conventions

- Every route declares `response_model` and explicit status codes. Request and response schemas live in `app/api/v1/schemas/`, one model per operation; request models use `ConfigDict(extra="forbid")` and bounded fields; never expose ORM models.
- Dependencies live in `app/api/deps.py`: `get_session`, `require_caller(policy, role)` (the chain; it returns a `Caller` with the resolved user and roles, never the raw token claims), `anonymous_limit(policy)` for routes without a caller, and one provider per use case.
- Errors follow `docs/spec/15-errors.md` (specific `TicketLabError` subclasses, problem details, fail closed) and logging follows `14-logging.md`; both are summarised in `.claude/rules/logging-and-errors.md`. Never ad-hoc error dicts or `HTTPException` with free text.
- Request bodies over 64 KB answer 413 `payload_too_large`; bodies other than `application/json` answer 415.
- `POST /api/v1/reservations` requires the `Idempotency-Key` header; a missing key is a 400.
- Webhooks verify timestamp (±300 s) and HMAC over `timestamp.raw_body` against the active secrets before parsing the body, then store the decision, commit, enqueue `process_payment(payment_id)` and answer 202 (ADR 0019). `process_payment` checks amount and currency (S-03).
- `RequestContextMiddleware` (pure ASGI, outermost) sets the request id and writes the access log. Order on every route: request id → `X-Origin-Verify` (aws) → client address → `Host` → body guard (middlewares) → IP bucket → authentication → identity bucket → role (`require_caller(policy, role)`) → ownership (service). Reservation routes add `AbandonmentGuard` in the MVP; iteration 2 adds, for queued events only, `IdentityLevelGuard → IdentityCutoffGuard → AdmissionGuard → AbandonmentGuard → RiskGuard (→ HumanChallenge)` on queue and reservation routes (`12-bot-defense.md`).
- Rate limits use the GCRA Lua script with independent buckets per identity and per IP; never a combined key. Buckets are named by policy, one `RateLimitPolicy` member per row of the `06-api.md` table, never by route.
- Limits and Redis keys use `identity_hash`, not `user_id`.
- `AwsInfrastructure` sets `docs_url=None`, `openapi_url=None` and never mounts dev routes (`/auth/dev-token`, `/dev/checkin`) or the local Lambda runner; the fake gateway is mounted only when `fake_gateway_enabled` (`10-design.md`).
- `X-Origin-Verify` and the IP bucket are skipped only where `06-api.md` says so: `/api/v1/health*` (both; the origin check only for a loopback peer, any other peer gets 404) and the webhook (IP bucket only; the internal caller sends `X-Origin-Verify`). The client IP comes from `CloudFront-Viewer-Address` in `aws` (missing → 403, fail closed) and from the socket peer in `local`.
- `FileStorage` (local) signs presigned URLs with `s3_public_endpoint_url` and talks to MinIO with `s3_endpoint_url`; the AWS adapter uses `region_name="us-east-1"` with virtual-hosted addressing so URLs match the CSP host.
- Settings come from `pydantic-settings` (`app/infrastructure/settings.py`); `runtime` selects `local` or `aws` adapters. Every entry point (API factory, Celery, Alembic) builds them with `load_settings()`, which fails closed with `ConfigurationError` carrying field names only, never input values (S-16).

## Database

- One async service layer for both processes (`02-architecture.md` "Execution model", ADR 0011). API: async engine (asyncpg), one session per request, `async with session.begin()` around each use case. Workers: a per-process `asyncio.Runner` created in `worker_process_init`, holding its own async engine, Redis client and adapters; each task body is `runner.run(service.execute(...))`. Never `asyncio.run()` per task, never an engine at import time, no psycopg. Alembic uses the async `env.py` on asyncpg.
- Port methods that do I/O are `async def`. Adapters over blocking SDKs (boto3, the local Lambda runner) wrap each call in `asyncio.to_thread`; nothing blocking runs on the event loop. `CeleryTaskDispatcher` uses its own threads instead (ADR 0015).
- Capacity changes use one conditional `UPDATE ticket_types SET held = held + :q WHERE ... AND sold + held + :q <= capacity` per item, always in `ticket_type_id` order, and rely on the `sold + held <= capacity` CHECK as the last barrier.
- Purchase limits (per identity in F1, per payment fingerprint in F2) are computed in PostgreSQL inside the transaction after `pg_advisory_xact_lock(hashtextextended(<scope key>, 0))`; never with a Redis counter. Row locks follow the order payment → reservation → ticket types (`05-async.md`).
- Connect as `ticketlab_app` (DML only) with `sslmode=verify-full`; Alembic runs as `ticketlab_migrator`.
- Every schema change is an Alembic migration with a meaningful message; never edit an applied migration.

## Celery

- Services enqueue only through the `TaskDispatcher` port, after commit. Queues, routes and settings live in `app/infrastructure/celery_config.py` (ADR 0015).
- Tasks live in `app/worker/tasks/`, take IDs (never ORM objects or personal data), run one service through the process's `asyncio.Runner` and contain no business logic (Command). They are routed by name to `default`, `payments`, `tickets` or, for Beat tasks that the next run replaces, `periodic` (with `expires`, no retries, no dead-lettering; ADR 0018), as listed in `05-async.md`. A new route needs a worker with its queue in `-Q` in the same change. Run exactly one Beat process.
- Global config: `task_acks_late=True`, `task_reject_on_worker_lost=True`, `task_retry_on_worker_lost=True` (ADR 0020), `task_acks_on_failure_or_timeout=False` (final failures reach `dead_letter`), `worker_prefetch_multiplier=1`, `worker_hijack_root_logger=False`, `task_ignore_result=True`, JSON serializer only.
- Retries: `autoretry_for` only on transient errors, exponential backoff with `retry_backoff_max=MAX_COUNTDOWN_S` (16 s, the longest wait allowed on a work queue; ADR 0016), max retries as specified. Every task, Beat ones included, sets `max_retries` and `default_retry_delay=LOST_PROCESS_DELAY_S`, the wait after its process dies. Exhausted tasks end in the dead-letter queue (dropped on `periodic`).
- Idempotency: check state first, then act, under a lock or a condition that also holds when two runs overlap (a long RabbitMQ alarm redelivers a message whose first run is still going); record work that is not naturally idempotent in `processed_tasks`.

## Testing

- pytest, pytest-asyncio, httpx `AsyncClient` with `ASGITransport`, testcontainers for PostgreSQL, Redis and RabbitMQ in integration tests.
- Unit tests for `app/domain/` must not touch IO.
- `tests/contract/`: one suite per port, parameterised over the local and AWS adapters (moto for AWS where possible).
- `tests/security/`: one test per applicable S-xx control.
- `tests/logging/`: the logging tests in `14-logging.md`, marked `@pytest.mark.logging` (registered in `pyproject.toml`) and protected like the security tests.
- Use factories for test data; no shared mutable fixtures between tests.
- The twelve MVP scenario tests carry `@pytest.mark.scenario` (registered in `pyproject.toml`), so `uv run pytest -m scenario` runs exactly them. The Python 3.14 guard tests in `tests/runtime/` carry `@pytest.mark.runtime` (also registered) and are listed in `docs/spec/13-runtime.md`.

## boto3 (AWS adapters)

- Clients are created once in the FastAPI `lifespan` (or the worker bootstrap) and injected; never inside loops, request handlers or hot paths.
- Catch typed errors through `client.exceptions.<Name>`; import `ClientError` only from `botocore.exceptions`; translate them into domain exceptions. Never an empty `except`.
- Use `client.get_paginator(...)` instead of manual `NextToken` loops.
- No emojis in code, docstrings, comments, logs or messages.
