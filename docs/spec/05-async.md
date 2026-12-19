# 05 · Async work: Celery, RabbitMQ, Redis

RabbitMQ delivers at least once, so every task must tolerate running twice. Tasks follow the
Command pattern: a task deserialises IDs and calls the same service the API uses; it contains no
business logic of its own (`10-design.md`).

## Celery application

- App: `app/worker/celery_app.py`, name `ticketlab`.
- Broker: `amqp://ticketlab:...@rabbitmq:5672/ticketlab` (user and vhost `ticketlab`, S-12). Queues are
  durable and messages persistent (Celery's default); RabbitMQ keeps its data in a named volume so a
  container restart does not lose pending countdowns. Result backend: `redis://redis:6379/1` with
  `task_ignore_result=True` (no task returns a value anyone reads; results would only fill Redis).
- Execution model: tasks are synchronous Celery functions that run the shared async services through
  a per-process `asyncio.Runner` created in `worker_process_init` (`02-architecture.md`, ADR 0011).
  Never `asyncio.run()` per task and never an engine created at import time.
- `task_serializer="json"`, `accept_content=["json"]`, `task_acks_late=True`,
  `task_reject_on_worker_lost=True`, `task_acks_on_failure_or_timeout=False`, `worker_prefetch_multiplier=1`,
  `worker_hijack_root_logger=False`, `timezone="UTC"`.
- A child whose `worker_process_init` fails exits (`SystemExit(78)`, EX_CONFIG) before taking any
  task: Celery swallows exceptions raised by signal receivers, and a child without its runtime would
  otherwise fail every task it takes. The parent respawns it; prefetched messages stay unacked.
- Each task runs in a fresh copy of the caller's `contextvars` context: values bound before the task
  are visible inside it, and nothing a task binds leaks into the next task in the same child.
- `control_queue_exclusive=True` and `event_queue_exclusive=True`: RabbitMQ 4 denies transient
  non-exclusive queues (deprecated feature `transient_nonexcl_queues`), and Celery's remote-control
  (`pidbox`) and event queues are transient. Exclusive queues are still allowed; task queues stay
  durable.
- Celery acknowledges failed late-ack tasks by default; `task_acks_on_failure_or_timeout=False` makes a
  final failure reject the message without requeue so it reaches `dead_letter`. An integration test
  asserts that a task failing after its last retry lands in `dead_letter`.
- RabbitMQ's default consumer acknowledgement timeout is 30 minutes; countdowns stay well below it
  (the longest is 10 minutes). Never schedule countdowns of hours.

## Queues and workers

| Queue | Worker command | Concurrency local / AWS | Purpose |
| --- | --- | --- | --- |
| `payments` | `uv run celery -A app.worker.celery_app worker -Q payments -c 2` | 2 / 1 | Payment processing; must never wait behind PDFs |
| `tickets` | `... -Q tickets -c 2` | 2 / 1 | PDF generation |
| `default` | `... -Q default -c 4` | 4 / 2 | Everything else |

In AWS everything shares one 2 GB instance with the API, RabbitMQ and Redis, so concurrency is lower
(set through `CELERY_CONCURRENCY` in `compose.aws.yml`), each worker runs with
`--max-memory-per-child=200000` (KB) and the instance has a 2 GB swap file (`infra/README.md`). The
queue separation, not the process count, is what keeps payments flowing.

Every queue is declared with `x-dead-letter-exchange=dlx`. Messages rejected after the last retry
land in queue `dead_letter`, bound to exchange `dlx`, for inspection in the management UI (15672).

## Tasks

| Task | Queue | Trigger | Retries | Idempotency guard |
| --- | --- | --- | --- | --- |
| `expire_reservation(reservation_id)` | default | countdown until `expires_at` after reserving; `sweep_expired_reservations` | 3, exponential | Acts only if status is `HELD` and `expires_at <= now`; `HELD` but early → re-enqueue with the remaining seconds |
| `sweep_expired_reservations()` | default | Beat, every 60 s | none (next run retries) | Only enqueues `expire_reservation` for `HELD` rows with `expires_at < now - 30 s` (limit 500 per run) |
| `process_payment(provider_ref, status, amount_cents, currency, payment_fingerprint)` | payments | Webhook | 5, exponential | Payment terminal status; row locks payment → reservation; advisory lock per (event, fingerprint) |
| `generate_ticket_pdf(ticket_id)` | tickets | Reservation confirmed | 3 | Only if `PENDING_PDF`; deterministic S3 key |
| `send_fake_webhook(payment_id, decision, test_card)` | default | Fake gateway decision | 3 | Deduplicated downstream by `process_payment` |
| `relay_outbox()` | default | Beat, every 10 s | none (next run retries) | `published_at` + `FOR UPDATE SKIP LOCKED`, batches of 100 in `created_at` order |
| `reconcile_stock()` | default | Beat, every 5 min | none | Recomputes from PostgreSQL |
| `daily_sales_report()` (iteration 2) | default | Beat, 03:00 UTC | 2 | Overwrites the day's CSV |
| `noop()` | default | Tests and manual checks only (never Beat, never the API) | none | No state: it only runs the dependency check (`SELECT 1`, Redis `PING`, broker connect) |

`noop` is a verification task for the async execution model (ADR 0011), not a business task. It
exists to prove, with a real prefork worker, that each child process builds its own `asyncio.Runner`,
async engine and Redis client in `worker_process_init` and runs an async call through them. It
contains no business logic and calls no service.

`expire_reservation` sets `EXPIRED`, decrements `ticket_types.held` and writes outbox
`ReservationExpired` in one transaction; after commit it releases the Redis stock and increments
`abandon:{event_id}:{identity_hash}` (S-23), all only when the guard passes. A buyer cancellation
(`DELETE /reservations/{id}`) does the same releases and the same increment (F1 in `04-flows.md`).

Locks are always taken in the same order to avoid deadlocks: payment → reservation → ticket types in
`ticket_type_id` order. Advisory locks (per identity and event in F1, per fingerprint and event in
F2) are transaction-scoped (`pg_advisory_xact_lock`) and taken before any row lock.

`reconcile_stock` sets `stock:{id} = capacity - sold - held` for every ticket type of
published events, using a short Redis lock `lock:reconcile` to avoid overlapping runs.

## Redis keys

| Key | Type | TTL | Use |
| --- | --- | --- | --- |
| `stock:{ticket_type_id}` | int | none | Available units; changed only by Lua scripts, `reconcile_stock` and publish |
| `rl:id:{identity_hash}:{route}` | GCRA state | bucket period | Rate limit per identity (Lua GCRA) |
| `rl:ip:{ip_hash}:{route}` | GCRA state | bucket period | Independent bucket per client IP from `CloudFront-Viewer-Address` |
| `wr:{event_id}:queue` | sorted set | until event end | Waiting room, one member per identity (S-21) |
| `wr:{event_id}:issued:{identity_hash}` | string | until event end | Admission token issued once |
| `wr:{event_id}:used:{jti}` | string | 15 min | Admission token consumed (single use) |
| `abandon:{event_id}:{identity_hash}` | int | 30 min, reset on every increment (`INCR` then `EXPIRE 1800`) | Expired or cancelled reservations; ≥ 2 blocks reserving (S-23) |
| `risk:ja4ip:{sha256}` | HyperLogLog | 10 min | Distinct identities per JA4 + IP (S-24) |
| `cache:event:{id}` | JSON | 60 s | Event detail; deleted on edit or publish |
| `cache:search:{sha1(query)}` | JSON | 60 s | Search results |
| `lock:reconcile` | string | 60 s | Mutual exclusion for `reconcile_stock` |
| `celery-task-meta-*` | Celery | 1 day | Result backend |

Redis is never a broker in this design and never a source of truth. Only public data is cached.
The per-identity limit of 6 is not a Redis counter: it is computed in PostgreSQL under an advisory
lock (F1), so it cannot drift or expire early.

## Hardening

- Exactly one Beat process; two would duplicate scheduled tasks.
- RabbitMQ: `guest` deleted, user `ticketlab` on vhost `ticketlab`, password from `ticketlab/app`;
  management UI not published, reached through SSM port forwarding.
- Redis: `requirepass` (or an ACL user) from `ticketlab/app`; not published outside the Docker network.
- Task arguments and results never carry tokens, QR payloads or personal data.
- Logging and failures: tasks log `task.succeeded`, `task.noop`, `task.retry_scheduled` and `task.failed`
  (`14-logging.md`); domain errors end the task without retry (`15-errors.md`); `correlation_id` travels
  in message headers, never in arguments.

## Lua script `reserve_stock`

Input: `KEYS = stock keys`, `ARGV = quantities` in the same order. For each key, if
`GET key` is nil return `{-1, index}` (cold key); if lower than its quantity return `{0, index}`
(short). If all pass, `DECRBY` each and return `{1}`. The mirrored `release_stock` script does
`INCRBY` for each key.
