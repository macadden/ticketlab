---
name: celery-task
description: Use when adding or changing a Celery task, Beat schedule, queue routing, outbox event or Redis Lua script in TicketLab. Ensures Command-shaped, idempotent, crash-safe tasks that match docs/spec/05-async.md.
---

# Celery Task

1. The task must have a row in `docs/spec/05-async.md` (name, queue, trigger, retries, idempotency guard). If not, add it to the spec first.
2. Location `app/worker/tasks/<area>.py`, task defined at module level. Signature takes IDs (`uuid.UUID`, serialised as strings) and primitive values only, with every annotation importable at runtime (no `TYPE_CHECKING`-only types: R-01 in `13-runtime.md`). The body runs one async service through the worker process's `asyncio.Runner` (`runner.run(service.execute(...))`, ADR 0011) and returns nothing (`task_ignore_result=True`). Never `asyncio.run()` per task, never a new engine per task. No business logic.
3. Idempotency: the service checks state before acting; non-idempotent side effects are recorded in `processed_tasks` or use deterministic keys. Write the guard first, then the effect.
4. Crash safety: assume the worker dies after any line. A rerun must complete or no-op. Take advisory locks first (`pg_advisory_xact_lock`, `05-async.md`), then row locks with `FOR UPDATE` in the fixed order payment → reservation → ticket types by `ticket_type_id`. Redis side effects (stock release, abandonment counter) run after commit.
5. Routing by task name to `default`, `payments` or `tickets`, declared with `x-dead-letter-exchange=dlx`, or to `periodic` for Beat tasks that the next run replaces: `expires` equal to the period, no retries, no dead-letter exchange (ADR 0018). Some worker in Compose must have the queue in its `-Q`.
6. Retries: `autoretry_for` with transient exceptions only, `retry_backoff=True`, `retry_backoff_max=MAX_COUNTDOWN_S`, `max_retries` from the spec. Every task, Beat ones included, sets `max_retries` and `default_retry_delay=LOST_PROCESS_DELAY_S`: a process that dies counts as a retry and waits that value, not the backoff (ADR 0020). No countdown, ETA or manual `self.retry()` wait above 16 s; longer waits use a wait queue (ADR 0016).
7. Events for other components go to `outbox_events` in the same transaction; only `relay_outbox` publishes.
8. Redis: stock only through `reserve_stock` / `release_stock` or `reconcile_stock`; code that raises the units available writes a new release marker (ADR 0017); set the TTL from the Redis keys table; keys use `identity_hash`.
9. Never put tokens, QR payloads, emails or presigned URLs in arguments, results or logs.
10. Logging and failures (`docs/spec/14-logging.md`, `15-errors.md`): `task.succeeded`, `task.noop` and the audit events of the service; domain errors end the task without retry; only `retryable=True` and listed transient errors in `autoretry_for` (`task.retry_scheduled`); final failures reach `dead_letter`, except on `periodic` (`task.failed`). `correlation_id` comes from the message headers, never from arguments.
11. Tests: run the task twice, one after the other and overlapping (both seen waiting), and assert one effect; simulate the late or duplicated message; for long tasks, the Worker crash scenario; assert the log and audit events. Then delegate to `async-review-agent`.
