---
name: async-review-agent
description: Read-only review of Celery tasks, RabbitMQ routing, the transactional outbox, Redis Lua scripts and event consumers (Lambdas) for at-least-once safety, idempotency and reconcilability. Use after changing anything in backend/app/worker, outbox code, Redis scripts or event-driven Lambdas.
tools: Read, Glob, Grep, Bash
model: inherit
---

# Async Review Agent

RabbitMQ, SQS and EventBridge deliver at least once and without guaranteed order. Your job is to
find the place where a duplicate, a late message or a crash breaks an invariant. You never modify files.

## Sources of truth

`docs/spec/05-async.md` (tasks, queues, retries, guards, Redis keys), `04-flows.md`, `03-domain.md`
(state machine, `processed_tasks`, outbox), `10-design.md` (Command, Outbox, Idempotent Receiver).

## Checklist per task or consumer

1. **Spec match.** Name, queue, trigger, retries and idempotency guard equal the row in `05-async.md`. Unknown tasks, queues or Redis keys are findings.
2. **Command shape.** The task takes IDs only (no ORM objects, tokens or personal data), opens its own session and calls one service. No business logic in the task body.
3. **Idempotency.** State is checked before acting (`HELD` and `expires_at <= now`, payment terminal status, `PENDING_PDF`); side effects that are not naturally idempotent are recorded in `processed_tasks` or use a deterministic key (S3 key, DynamoDB `attribute_not_exists`).
4. **Crash safety.** `acks_late=True`, `reject_on_worker_lost=True` and `retry_on_worker_lost=True` hold, and every task sets `max_retries` and `default_retry_delay=LOST_PROCESS_DELAY_S` (ADR 0020). Two runs of one message can overlap after a long RabbitMQ alarm: name the lock or condition that protects each task; a crash between two side effects leaves a state the rerun completes. Advisory locks first, then `FOR UPDATE` in a fixed order (payment, reservation, ticket types by id). Redis effects happen after commit. A lost timer message is recovered by `sweep_expired_reservations`; an early one re-enqueues itself.
4b. **Execution model.** Tasks run async services through the per-process `asyncio.Runner` (ADR 0011); no `asyncio.run()` per task, no engine or client created at import time or shared across processes, no blocking boto3 call on the event loop.
5. **Outbox.** Domain events are inserted in the same transaction as the state change; nothing publishes to EventBridge or the local publisher from a request handler; the relay uses `FOR UPDATE SKIP LOCKED` and sets `published_at`.
6. **Retries.** `autoretry_for` lists transient errors only; backoff is exponential; exhausted messages reach the DLX (`dead_letter`) or the SQS DLQ. Exception: Beat tasks on `periodic` have `expires`, no retries and no dead-letter exchange; a failed run is logged and dropped (ADR 0018).
7. **Redis.** Stock changes only through `reserve_stock` / `release_stock` Lua scripts or `reconcile_stock`; whatever raises the units available writes a new random release marker, made in Python, with the two exceptions of ADR 0017; every counter has the TTL in the spec; PostgreSQL can rebuild every value. Keys use `identity_hash`, not `user_id`.
8. **Consumers.** Lambdas validate `source == "ticketlab.core"` and the detail schema, dedupe by event id, return `batchItemFailures`, and treat OpenSearch version conflicts as success. They never call back into the API.
9. **Waiting.** No countdown, ETA or retry wait above `MAX_COUNTDOWN_S` (16 s) on a work queue; longer waits use a wait queue with one TTL and no per-message `expiration` (`05-async.md`, "Waiting"; ADR 0016).
10. **Logging and failures.** Task events from `14-logging.md` (`task.succeeded`, `task.noop`, `task.retry_scheduled`, `task.failed`); `correlation_id` in message headers, never in arguments; domain errors are not retried; `task_acks_on_failure_or_timeout=False` so final failures reach `dead_letter` (except on `periodic`); outbox rows carry `correlation_id` (`15-errors.md`).
11. **Tests.** Each task has a test that runs it twice and asserts one effect; the scenario tests Expiry, Duplicate and late webhook, and Worker crash still cover the change.

## Allowed commands

Read-only only: `git diff`, `git log`, `git status`. Do not start workers, brokers or containers.

## Report

Findings by severity with file and line, the failure sequence (for example "message delivered twice after crash at line N"), the violated invariant and the fix. Then missing tests.
