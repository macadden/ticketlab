# 05 · Async work: Celery, RabbitMQ, Redis

RabbitMQ delivers at least once, so every task must tolerate running twice. Tasks follow the
Command pattern: a task deserialises IDs and calls the same service the API uses; it contains no
business logic of its own (`10-design.md`).

## Celery application

- App: `app/worker/celery_app.py`, name `ticketlab`. Queues, routing and every setting below live in
  `app/infrastructure/celery_config.py`, shared with the producer ("Publishing" below; ADR 0015).
- Broker: `amqp://ticketlab:...@rabbitmq:5672/ticketlab` (user and vhost `ticketlab`, S-12). Queues are
  durable and messages persistent (Celery's default); RabbitMQ keeps its data in a named volume so a
  container restart does not lose waiting timers. Result backend: `redis://redis:6379/1` with
  `task_ignore_result=True` (no task returns a value anyone reads; results would only fill Redis).
- Execution model: tasks are synchronous Celery functions that run the shared async services through
  a per-process `asyncio.Runner` created in `worker_process_init` (`02-architecture.md`, ADR 0011).
  Never `asyncio.run()` per task and never an engine created at import time.
- `task_serializer="json"`, `accept_content=["json"]`, `task_acks_late=True`,
  `task_reject_on_worker_lost=True`, `task_retry_on_worker_lost=True`, `task_acks_on_failure_or_timeout=False`, `worker_prefetch_multiplier=1`,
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
  asserts that a task failing after its last retry lands in `dead_letter`. The setting is deprecated
  for Celery 6.0 and removed in 7.0; `task_acks_on_failure` and `task_acks_on_timeout` replace it.
- A task whose process dies is sent again and counted against `max_retries`, after its
  `default_retry_delay`: every task sets `LOST_PROCESS_DELAY_S` (4 s). With 3 retries it runs 4 times and ends in
  `dead_letter` with one `task.failed`; on `periodic`, with none, it runs once and is dropped (measured;
  ADR 0020).
- Three failures do not reach `dead_letter`, and their message is requeued without limit: a task over
  a hard time limit, so no task sets one until this is decided; a task that takes its whole
  container down, which nobody counts (accepted risk in `11-security.md`); and a task that raises
  `MemoryError`, which stops the whole worker, again after each restart (measured, ADR 0020; open until Day 4C).
- A retry is a new message. If RabbitMQ refuses it, Celery rejects the original, which goes to
  `dead_letter` at once, whatever retries were left. Expiry and payments recover through their sweeps
  ("Tasks" below), which send a new message and leave the one in `dead_letter` for inspection.
- RabbitMQ's default consumer acknowledgement timeout is 30 minutes; no message waits in a worker for
  anything near it ("Waiting" below). Work due at a far date, such as the waiting-room draw at
  `on_sale_at` (iteration 2), is found by a Beat task that polls for it (`draw_due_queues`).
- The worker has no socket timeouts, so under a RabbitMQ memory or disk alarm a publish of its own (a
  retry, a heartbeat) waits until the alarm ends. Measured for 51 s: the whole worker stops, then
  everything resumes and nothing reaches `dead_letter`. With short timeouts instead, the retry fails
  and its task goes to `dead_letter` with retries left. After about 3 minutes of alarm (measured:
  178 s) RabbitMQ closes the worker's connection and redelivers its unacknowledged messages. A task that
  is still running can then run twice at once, which its guards must allow. The likely cause is missed
  heartbeats while the worker is blocked; this is not proved. An early `expire_reservation` sends itself
  again through the dispatcher, whose 1 s timeouts do apply: that attempt fails, and Celery's retry of it waits like any other.
  `process_payment` publishes nothing of its own, so only its retry, sent by Celery, can wait for the alarm. If its
  message is redelivered while the first run is still going, the second run waits for the advisory lock, at most
  5 s (`statement_timeout`; then it is retried). It ends as `task.noop` if the first run committed, and applies the
  decision if it did not.

## Waiting

No message on a work queue carries a countdown or ETA, or waits between retries, for more than **16 s**
(`MAX_COUNTDOWN_S`). A worker keeps such a message unacknowledged until it is due, and with
`worker_prefetch_multiplier=1` it holds only as many messages as it has processes. Celery used to raise
that limit for each waiting message, but RabbitMQ 4 denies the global QoS this needs, so every wait
takes a process out of service: four 10-minute timers would stop `default`. 16 s is the longest wait the
tasks below need (the fifth exponential retry). Every retrying task sets `retry_backoff=True` and
`retry_backoff_max=MAX_COUNTDOWN_S`: Celery's defaults are 600 s, and 180 s for a retry without backoff
or a manual `self.retry()`. The wait after a lost process is `default_retry_delay`, not the backoff.
`tests/unit/test_long_waits.py` checks every dispatcher method and, for every task, its retries and that value.

Longer waits happen in RabbitMQ, in queues no worker consumes and that are not in `task_queues`
(ADR 0016). Their messages carry no countdown, ETA or `expiration`:

| Queue | TTL (`x-message-ttl`) | Delay it takes | Then |
| --- | --- | --- | --- |
| `expiry_wait` | 601 s: a full hold plus 1 s | more than 570 s | dead-lettered to `default` |
| `expiry_tick` | 30 s | up to 570 s | dead-lettered to `default`; an early task goes round again |
| none | – | 0 or less | published to `default` |

RabbitMQ only expires messages at the head of a queue, so each queue has a single TTL and nothing waits
behind a longer timer. With a healthy broker and worker, a full hold expires about 1 s late and one
that ends when its event starts up to about 31 s late. Dead-lettering uses no publisher confirms, so a
timer can be lost; `sweep_expired_reservations` is the recovery, at most about 2 minutes after
`expires_at`.

## Queues and workers

| Queue | Worker command | Concurrency local / AWS | Purpose |
| --- | --- | --- | --- |
| `payments` | `uv run celery -A app.worker.celery_app worker -Q payments -c 2` | 2 / 1 | Payment processing; must never wait behind PDFs |
| `tickets` | `... -Q tickets -c 2` | 2 / 1 | PDF generation |
| `default`, `periodic` | `... -Q default,periodic -c 4` | 4 / 2 | Everything else; `periodic` holds the Beat tasks that the next run replaces |

In AWS everything shares one 2 GB instance with the API, RabbitMQ and Redis, so concurrency is lower
(set through `CELERY_CONCURRENCY` in `compose.aws.yml`), each worker runs with
`--max-memory-per-child=200000` (KB) and the instance has a 2 GB swap file (`infra/README.md`). The
queue separation, not the process count, is what keeps payments flowing.

Every work queue except `periodic` is declared with `x-dead-letter-exchange=dlx`. Messages rejected after
the last retry land in queue `dead_letter`, bound to the fanout exchange `dlx`, for inspection in the management UI
(15672). Every worker declares the four queues, the two wait queues, `dlx` and `dead_letter` each time it
connects, before it consumes (`app/worker/topology.py`), whatever queue it serves: without `dead_letter`, RabbitMQ
would silently drop rejected messages. The producer declares the queue it publishes to and
`default`, where the wait queues send their messages, once per connection.
`task_create_missing_queues=False` makes a misspelt queue an error.

### Periodic messages

Beat sends its tasks to `periodic` with `expires` equal to their period, so an hour without a worker does not
leave a pile of sweeps. The queue has no dead-letter exchange: on `default`, each expired message would
reach `dead_letter` among the real failures (ADR 0018). A failed run is logged as `task.failed` and
dropped, because the next one replaces it.

RabbitMQ drops expired messages only at the head of a queue, so a 300 s message keeps expired 60 s ones
behind it. After one hour without a worker (measured with times scaled 100 times) at most 8 messages
waited, and 38 to 39 with `relay_outbox` every 10 s. That was with two tasks; `sweep_unapplied_payments` adds at
most about 5 more (calculated: the 60 s messages behind one of 300 s). A worker that arrives late gets only the few that have
not expired, 0 to 4 when measured: RabbitMQ drops the others, and the worker's own check of `expires` is a second barrier.

Nothing reports a queue without a consumer, and Beat's healthcheck does not see it.
`tests/unit/test_compose_celery.py` requires every queue used in `TASK_ROUTES` or `BEAT_SCHEDULE` to be in the
`-Q` of a Compose worker: a new route and its worker arrive in the same change.

RabbitMQ refuses to redeclare a queue with other arguments (406 `PRECONDITION_FAILED`, and the worker
exits), so changing them means deleting the queue first; the steps are in `infra/README.md`.

## Publishing

Services enqueue through the `TaskDispatcher` port, after commit, never through Celery (ADR 0015).
`CeleryTaskDispatcher` publishes with a producer-only app: no result backend, never the current app.

- Publisher confirms, plus `mandatory=True`, which turns a missing queue into an error.
- One immediate retry, because the first publish after a broker restart finds a dead connection.
- 1 s timeouts to connect, to confirm and on the socket, and 5 s for the whole publish, on 4 threads
  of its own. Under a RabbitMQ memory or disk alarm a publish fails within that limit.
- Any failure raises `DependencyUnavailable`. A timeout is an unknown outcome: the message may still
  be delivered, and be delivered twice after a retry, which idempotent tasks tolerate.

## Redis client

The one Redis client per process never retries (`Retry(NoBackoff(), 0)`). A connection error is an
unknown outcome, and repeating a decrement that Redis already applied would take the stock twice;
the client's default retries also took 3 to 5 s to answer 503 with Redis down. Connections opened
before a Redis restart are detected as closed when taken from the pool and reopened, so the API
recovers by itself without a failed request (`tests/integration/test_redis_recovery.py`).

## Tasks

| Task | Queue | Trigger | Retries | Idempotency guard |
| --- | --- | --- | --- | --- |
| `expire_reservation(reservation_id)` | default | After reserving, once `expires_at` arrives ("Waiting" above); `sweep_expired_reservations` | 3, exponential | Acts only if status is `HELD` and `expires_at <= now`; `HELD` but early → send again with the time left |
| `sweep_expired_reservations()` | periodic | Beat, every 60 s | none (next run retries) | Only enqueues `expire_reservation` for `HELD` rows with `expires_at < now - 60 s` (limit 500 per run, oldest first) |
| `process_payment(payment_id)` | payments | Webhook, after storing the decision | 3, exponential | Only a `PENDING` payment with a stored decision, checked again under its row lock; advisory lock per (event, fingerprint), then row locks payment → reservation, with every state condition re-checked under them (F2) |
| `sweep_unapplied_payments()` | periodic | Beat, every 60 s | none (next run retries) | Only enqueues `process_payment` for `PENDING` payments with a stored decision and `recover_at <= now` (limit 100 per run, oldest first), then moves each one back if it is still `PENDING` (ADR 0019) |
| `generate_ticket_pdf(ticket_id)` | tickets | Reservation confirmed | 3 | Only if `PENDING_PDF`; deterministic S3 key |
| `send_fake_webhook(payment_id, decision, test_card)` | default | Fake gateway decision | 3 | Deduplicated downstream by `process_payment` |
| `relay_outbox()` | periodic | Beat, every 10 s | none (next run retries) | `published_at` + `FOR UPDATE SKIP LOCKED`, batches of 100 in `created_at` order |
| `reconcile_stock()` | periodic | Beat, every 5 min | none (next run retries) | Relative corrections guarded by a release marker ("Reconciling the stock" below) |
| `daily_sales_report()` (iteration 2) | default | Beat, 03:00 UTC | 2 | Overwrites the day's CSV |
| `draw_due_queues()` (iteration 2) | periodic | Beat, every 10 s | none (next run retries) | Per event: exclusive waiting-room advisory lock, then `queue_drawn_at IS NULL` re-checked under `FOR NO KEY UPDATE`; the Redis load is `ZADD GT` from `queue_entries`, so a rerun after a crash only reloads (F8) |
| `send_fake_kyc_webhook(verification_id, outcome)` (iteration 2) | default | Fake identity provider decision | 3 | Deduplicated downstream by `process_identity_result` |
| `process_identity_result(provider_ref, status, reason)` (iteration 2) | default | Identity webhook | 5, exponential | Verification must be `PENDING`; `provider_ref` unique; row locks verification → user (F9) |
| `noop()` | default | Tests and manual checks only (never Beat, never the API) | none | No state: it only runs the dependency check (`SELECT 1`, Redis `PING`, broker connect) |

`noop` is a verification task for the async execution model (ADR 0011), not a business task. It
exists to prove, with a real prefork worker, that each child process builds its own `asyncio.Runner`,
async engine and Redis client in `worker_process_init` and runs an async call through them. It
contains no business logic and calls no service.

`draw_due_queues` is thin (ADR 0011): it lists the due events without locks and runs the
`DrawWaitingRoom` service once per event through the worker's `asyncio.Runner`. The transaction,
its isolation level and its lock order are in F8 (`04-flows.md`) and below.

`expire_reservation` sets `EXPIRED`, decrements `ticket_types.held` and writes outbox
`ReservationExpired` in one transaction; after commit it increments `abandon:{event_id}:{identity_hash}`
(S-23) and releases the Redis stock, all only when the guard passes. A buyer cancellation
(`DELETE /reservations/{id}`) does the same increment and the same releases (F1 in `04-flows.md`).

`sweep_expired_reservations` reads the overdue ids without locks, ends its transaction and then publishes them one by
one. It stops at the first broker failure, because each failed publish can take 5 s and 500 of them would
hold a worker process for 40 minutes; it logs how many were confirmed and fails once. The next run finds
the rest still overdue, and a reservation sent twice is harmless. The margin is longer than the 31 s
that a healthy short hold can take, so a sweep that finds something means lost or delayed timers.

`sweep_unapplied_payments` works the same way on the payments whose decision is stored and not applied
(ADR 0019), with one difference: after the broker confirms each message, the payment moves back in a
transaction of its own, if it is still `PENDING`. `recover_at` becomes `now + least(60 s * 2^least(attempts, 6), 1 h)`
and `recovery_attempts` grows by one. So payments that always fail cannot fill every run and keep the others
waiting, and none is ever given up. It stops at the first failure of RabbitMQ or PostgreSQL, and a payment row
that somebody holds for more than 5 s (`statement_timeout`) counts as one; a payment
that was not confirmed stays due. A payment sent twice, by two runs at once or because the move was lost, ends as
`task.noop`. The new message carries the `correlation_id` of the sweep, not that of the webhook.

Locks are always taken in the same order to avoid deadlocks: payment → reservation → (iteration 2)
`queue_entries` → ticket types in `ticket_type_id` order; from iteration 2, identity verification → user (F9). Advisory locks (per
identity and event in F1, per fingerprint and event in F2, per event for the waiting room in F8) are
transaction-scoped and always taken before any row lock, with no exceptions. When the key needs data
from a row, the transaction reads it first without a lock, only if it cannot change (F2 reads
`event_id` and the stored decision), and re-checks every state condition once the row locks are held.

| Advisory lock | Key | Mode | Taken by | Then |
| --- | --- | --- | --- | --- |
| Purchase limit per identity (F1) | `hashtextextended(:event_id \|\| ':' \|\| :identity_hash, 0)` | exclusive (`pg_advisory_xact_lock`) | `POST /reservations` | the buyer's `HELD` reservation `FOR UPDATE` (a returned row answers 409 `reservation_already_active`) → (queued events, iteration 2) the caller's `queue_entries` row `FOR SHARE` → ticket types in `ticket_type_id` order → insert `reservations` |
| Purchase limit per payment method (F2) | `hashtextextended(:event_id \|\| ':' \|\| :payment_fingerprint, 0)` | exclusive (`pg_advisory_xact_lock`) | `process_payment`, after reading `event_id` and the stored decision without locks | payment row → reservation row → ticket types in `ticket_type_id` order; every state condition re-checked under the locks |
| Waiting room per event (F8, iteration 2) | `hashtextextended('wr:' \|\| :event_id, 0)` | shared (`pg_advisory_xact_lock_shared`) for join and rejoin; exclusive (`pg_advisory_xact_lock`) for the draw | `POST /queue`, `DrawWaitingRoom` | join: insert the `queue_entries` row; rejoin: that row `FOR UPDATE`, then its update; draw: event row `FOR NO KEY UPDATE`, then `queue_entries` rows |

Key spaces: the waiting-room key hashes a string that starts with `wr:`, while the purchase-limit
keys hash strings that start with an event UUID, so the two families never share a key; they could
only meet through a 64-bit hash coincidence, which at worst serialises two unrelated transactions.

Isolation level: transactions that rely on an advisory lock to see rows committed by others (F1,
F2, and the waiting-room join and draw in F8) run at READ COMMITTED, PostgreSQL's default, and read
those rows in a statement after the lock call. Under REPEATABLE READ or SERIALIZABLE the snapshot
is taken at the first statement, the lock call itself, before it waits, so rows committed during
the wait would be invisible. Never raise their isolation level.

The draw locks the event row with `FOR NO KEY UPDATE`, never `FOR UPDATE`. If the draw used
`FOR UPDATE`, a join holding the shared advisory lock would wait for that row (its insert into
`queue_entries` checks the foreign key with `FOR KEY SHARE`, which `FOR UPDATE` blocks) while the
draw waited for the exclusive advisory lock; PostgreSQL would detect that deadlock and abort one
transaction (F8). `FOR NO KEY UPDATE` does not conflict with `FOR KEY SHARE`, so the cycle cannot
form.

Reservation order (F1), checked pair by pair for cycles:

- Reservation: identity advisory lock → the buyer's `HELD` reservation `FOR UPDATE` → (queued
  events) its `queue_entries` row `FOR SHARE` → ticket types in `ticket_type_id` order → insert.
- `expire_reservation` and the buyer cancellation: the reservation row → ticket types in
  `ticket_type_id` order.
- Checkout (F2 step 1): the reservation row `FOR UPDATE` → insert into `payments`. It reads the
  existing payment without a lock and never waits for a payment row: `process_payment` holds that row
  while it waits for the reservation, so a checkout that wanted both would deadlock with it.
- Storing a decision (the webhook, F2 step 4): the payment row, in one `UPDATE`, and nothing else.
- `process_payment`: fingerprint advisory lock → payment row → reservation row → ticket types in
  `ticket_type_id` order.
- `sweep_unapplied_payments`: the payment row, in one `UPDATE` per transaction, and nothing else. Its
  read takes no lock.

No pair waits on the other in opposite orders. A reservation waits for another transaction's
reservation row only in step 7.2, when it holds nothing but its identity advisory lock, which
expiry, cancellation and payment never take. Once past step 7.2 it holds ticket types but waits
for no reservation row: the buyer has no `HELD` reservation left for the unique index to wait on,
and the advisory lock keeps a second reservation of the same buyer out. (The same key sent for two
events is the one case where the insert waits: for the other transaction's entry in
`uq_reservations_buyer_idempotency_key`. The other one is past its own ticket types, of another event,
and waits for nothing, so there is no cycle.) Expiry, cancellation and
payment may then wait for its ticket types, which it releases at commit. Reservations of
different buyers lock ticket types in the same order, and the waiting-room transactions below
never lock reservations or ticket types.

Waiting-room order (iteration 2), checked pair by pair for cycles:

- Reservation for a queued event (F1): identity advisory lock → the buyer's `HELD` reservation
  `FOR UPDATE` → the caller's `queue_entries` row `FOR SHARE` → ticket types in `ticket_type_id`
  order → insert `reservations`. So `queue_entries`
  always comes before ticket types.
- Join: waiting-room advisory lock (shared) → insert into `queue_entries` (its foreign key takes
  `FOR KEY SHARE` on the event row).
- Rejoin: waiting-room advisory lock (shared) → the caller's `queue_entries` row `FOR UPDATE`.
- Draw: waiting-room advisory lock (exclusive) → event row `FOR NO KEY UPDATE` → `queue_entries` rows.
- Token issue (`/queue/me`): one `UPDATE` of the caller's `queue_entries` row, holding no other lock.

No pair waits on the other in opposite orders. Join, rejoin and draw meet first at the
waiting-room advisory lock, so none of them holds a row while waiting for another's advisory
lock. A reservation and a rejoin take different advisory locks and meet only at one
`queue_entries` row; whichever holds it waits for nothing the other holds. A reservation needs an
admission token, which exists only after its event's draw committed, so it never overlaps that
draw; and since it locks its `queue_entries` row before any ticket type, a transaction holding a
ticket type never waits for a `queue_entries` row, while the draw never touches ticket types.

### Reconciling the stock

`reconcile_stock` brings `stock:{id}` towards `capacity - sold - held` for every ticket type of the
published events that have not started, without undoing work in flight (ADR 0017). For each one: (a)
read the release marker, creating it if it is missing, in one command; (b) read PostgreSQL in a short
transaction, without locks; (c) run a script with both. The order (a), (b) is essential.

- Too many units in Redis: subtracted at once, unless the marker changed or is missing.
- Too few: stored as a reading, and added when another reading at least 60 s later still misses them; only
  what both miss. A shortage is normally repaired in about 10 minutes. A release in the same instant can
  hide part of it from one reading: then it takes about 20, with no fixed maximum.
- A missing counter is left for the next reservation to load.

Every correction is relative. Work in flight in both readings is added by mistake and taken back later:
`+n` and then `-n` in `stock.drift_corrected`. Too many units are harmless, because PostgreSQL refuses the sale.

Rule for any code: **whatever raises the units available, in PostgreSQL or in Redis, writes a new marker.** The two
exceptions, loading a missing key and the shortage correction above, are safe because the units they
add count as a real excess if they were in flight (proof in ADR 0017).

`lock:reconcile` keeps runs from overlapping for up to 60 s. It holds a random token and only its owner deletes it; a run
that does not get it ends as `task.noop`. The corrections are also safe without it (ADR 0017).

## Redis keys

| Key | Type | TTL | Use |
| --- | --- | --- | --- |
| `stock:{ticket_type_id}` | int | none | Available units; changed only by Lua scripts (`reconcile_stock` included) and by loading it (`SET NX`: never overwrites a loaded key) |
| `stock_marker:{ticket_type_id}` | string | none | Release marker: 128 random bits made in Python, new in every `release_stock`; `reconcile_stock` creates it if missing (ADR 0017) |
| `drift:{ticket_type_id}` | hash `gap`, `at` | 15 min | Units that the last `reconcile_stock` found missing, and the Redis time in ms |
| `rl:id:{identity_hash}:{policy}` | GCRA state | at most the bucket period | Rate limit per identity (Lua GCRA); `policy` is a row of the `06-api.md` rate limit table, shared by its routes |
| `rl:ip:{ip_hash}:{policy}` | GCRA state | at most the bucket period | Independent bucket per client IP, or per /64 for IPv6 (keyed hash only, never the raw IP) from `CloudFront-Viewer-Address` |
| `wr:{event_id}:queue` | sorted set | until event end | Cache of the waiting room, one member per identity (S-21, S-30): a drawn entry scores its `position`, a late entry `10**12` + microseconds from `on_sale_at` to `joined_at`; written only with `ZADD GT` and rebuilt from `queue_entries` (F8) |
| `wr:{event_id}:drawn` | string | until event end | `queue_drawn_at` in epoch ms, set after the cache is loaded; missing while `queue_drawn_at` is set means the cache must be rebuilt (iteration 2) |
| `lock:wr:{event_id}:load` | string | 30 s (`SET NX EX 30`) | One cache load at a time; the expiry frees the queue if a loader crashes (iteration 2) |
| `abandon:{event_id}:{identity_hash}` | int | 30 min, reset on every increment (`INCR` and `EXPIRE 1800` in one Lua script: a key without TTL would block forever) | Expired or cancelled reservations; ≥ 2 blocks reserving (S-23) |
| `risk:ja4ip:{sha256}` | HyperLogLog | 10 min | Distinct identities per JA4 + client network (S-24; `14-logging.md`, "Client network") |
| `cache:event:{id}` | JSON | 60 s | Event detail; deleted on edit or publish (from Day 5, with the cache) |
| `cache:search:{sha1(query)}` | JSON | 60 s | Search results |
| `lock:reconcile` | string | 60 s | Mutual exclusion for `reconcile_stock`: random token, deleted only by its owner |
| `celery-task-meta-*` | Celery | 1 day | Result backend |

Redis is never a broker in this design and never a source of truth. Only public data is cached,
except the waiting room, whose order lives in `queue_entries` (PostgreSQL) and whose sorted set is
only a rebuildable cache (F8).

Version requirement: the waiting room writes with `ZADD GT`, which needs Redis 6.2 or later. The
pinned image is `redis:7.4.12-bookworm` (`infra/compose.local.yml`); never pin an older one.
The per-identity limit of 6 is not a Redis counter: it is computed in PostgreSQL under an advisory
lock (F1), so it cannot drift or expire early.

## Hardening

- Exactly one Beat process; two would duplicate scheduled tasks. Compose gives it a fixed `container_name`, so it
  cannot be scaled. It runs as the image's non-root user with its schedule file in the container's `/tmp`
  and no volume: recreating it only delays each task by one period. It needs RabbitMQ and nothing
  else. Its healthcheck is `celery inspect ping` (`--enable-remote-control`), which stops answering when
  the scheduler stalls. Memory: 94 MB idle and 174 MB during a ping when measured, limit 256 MB.
- `broker_connection_max_retries=None`: Beat and the workers never stop trying to reconnect. After Celery's default
  of 100 attempts a worker exits, and Beat's healthcheck would fail for good with its scheduler running.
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
(short). If all pass, `DECRBY` each and return `{1}`.

The mirrored `release_stock` script takes the stock keys and their marker keys, and as arguments the quantities
and one new marker. For each ticket type it writes the marker, always, and does `INCRBY` if the stock key
exists. A missing counter is skipped, because one created with only the released units would hide the rest of
the stock until `reconcile_stock`; the next reservation loads it from PostgreSQL. The marker comes from
Python (`secrets.token_hex(16)`), never from `math.random()` in Lua, which repeats its sequence after a
Redis restart. Neither script is ever repeated after an unknown outcome.
