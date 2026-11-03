# 0011 · One async service layer shared by the API and the Celery workers

- Status: accepted
- Date: 2026-10-23

## Context

The spec required two things that could not both hold: Celery tasks must call "the same service the
API uses" (Command pattern, `10-design.md`), and the workers used a separate synchronous SQLAlchemy
engine on psycopg 3 while the API is async on asyncpg. An async service cannot run on a sync session,
so the rule would have forced either duplicated services (sync and async) or business logic inside
tasks. The same problem applied to the ports: an async API calling boto3 directly blocks the event
loop.

## Decision

Services and I/O ports are async and written once. The API runs them on uvicorn's event loop. Each
Celery prefork child creates one `asyncio.Runner` in `worker_process_init`, builds its async engine,
Redis client and adapters inside that runner, and every task body is
`runner.run(service.execute(...))`; `worker_process_shutdown` disposes of them. Alembic uses the async
`env.py` on asyncpg, so psycopg is not a dependency. Adapters over blocking SDKs (boto3, the local
Lambda runner) call them through `asyncio.to_thread`. Details: "Execution model" in
`docs/spec/02-architecture.md`.

## Alternatives considered

- Sync services for everything, with the API calling them in a thread pool — throws away the reason
  FastAPI was chosen (async I/O) and makes the API the odd one out.
- Two implementations of each repository (async for the API, sync for the workers) — doubles the
  code and the tests, and the two drift.
- `asyncio.run()` inside each task — creates and destroys an event loop, an engine and a connection
  pool per message; asyncpg pools are bound to their loop, so connections cannot be reused.
- An async-native task queue instead of Celery — Celery with RabbitMQ is a learning goal of the
  project.

## Consequences

- One code path per use case, tested once; tasks stay thin.
- Each worker child holds its own pool: keep pool sizes small (2 to 4) so the API and the workers fit
  RDS `db.t4g.micro` connection limits.
- `test_celery_runtime.py` (`13-runtime.md`) runs a real worker through the runner, which also guards
  the Python 3.14 / Celery combination (R-01).
- A blocking call inside a service is now a bug that a review must catch; `async-review-agent` checks
  for it.
