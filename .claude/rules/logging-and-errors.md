---
paths:
  - "backend/**"
  - "lambdas/**"
  - "infra/**"
---

# Logging and error rules (apply on every change)

Source of truth: `docs/spec/14-logging.md` (streams, levels, schema, event catalogue, retention,
alerting) and `docs/spec/15-errors.md` (exception hierarchy, error catalogue, problem details).
Controls: S-16, S-26, S-27 in `11-security.md`. Logs, event names, error titles and details are in English.

## Logging

- Use `structlog` (`log = structlog.get_logger(__name__)`) in the backend and the standard `logging` module with `extra={...}` in Lambdas. Never `print`, never `logging.basicConfig` outside `app/infrastructure/logging/`.
- The first argument is a constant event name from the catalogue (`LogEvent` or `AuditAction`). Values go in keyword fields; no f-strings, `%` or `.format()` in logger calls.
- Only keys from the line schema or declared for the event. Add a new event or key to `14-logging.md` and to `app/infrastructure/logging/events.py` in the same change.
- Every successful state change logs its "OK" audit event (`outcome="success"`); every refused security-relevant action logs its failure event (`outcome="failure"`); every unexpected error logs once at ERROR with the stack (`outcome="error"`). A change whose COMMIT was never answered is `commit.outcome_unknown` (`outcome="unknown"`), never a success or a failure.
- Levels: client mistakes and business refusals are INFO; suspected abuse, retries and degradation are WARNING; unexpected failures are ERROR; broken invariants are CRITICAL. A 4xx is never ERROR.
- Audit through the injected `AuditTrail` port, never by writing to `ticketlab.audit` directly from services. `app/domain/` never logs.
- Log once, where the outcome is decided. Never log and re-raise; the only exception is `commit.outcome_unknown`, recorded by `audited_change` in place of the successes; the failures declared with them are recorded as they are. `log.exception` only in the last-resort handlers.
- Never log: tokens of any kind, `jti`, `Authorization`, presigned URLs or policies, signatures, secrets, `X-Origin-Verify`, request or response bodies, query strings, emails, names, user-written text, `raw_payload`, driver exception messages. IP, JA4, payment fingerprint and `Idempotency-Key` only as keyed hashes (`ip_hash`, ...).
- Access logs use the route template, never the raw path (`/door-staff/{email}` carries an email).
- Identity: `actor_id` is always `users.id`; the token's `iss`/`sub` appear only as `subject_hash` (S-28).
- Correlation: `request_id` from `RequestContextMiddleware`; `correlation_id` travels in Celery headers (never task arguments), `outbox_events.correlation_id` and the EventBridge `Detail`.
- Third-party loggers stay at the levels in `14-logging.md` (`sqlalchemy.engine` and `botocore` at WARNING); never `echo=True`.
- Lambdas: `LoggingConfig` JSON in the SAM template; never `setLevel` in code; same allow-list, redaction and sanitising as the backend, checked with the shared vectors.
- Infra: locally, `json-file` with `max-size: 10m` and `max-file: 3` on every service, logs only inside the Docker Desktop VM (no files, folders or volumes for logs on the Mac). In AWS, `awslogs` driver with `mode=non-blocking` on every EC2 container; log groups created with 14-day retention before use (Lambda groups declared in SAM); the instance role can only create streams and put events; alarms notify `ticketlab-alerts`. Account activity comes from CloudTrail event history (90 days, no trail).

## Errors

- Raise a specific `TicketLabError` subclass with its `code`; never `HTTPException` with a free-text detail, never a generic `Exception`, never `detail=str(exc)`.
- A new client-visible situation gets a new class and code in `15-errors.md` (catalogue row) in the same change; reuse an existing code only if the client would react the same way.
- `detail` comes only from the class `detail_template` with allow-listed `params`; sensitive context goes to `log_context`.
- Adapters and repositories translate driver errors (`asyncpg`, `redis`, `kombu`, `botocore`, OpenSearch) into TicketLab exceptions with `raise ... from exc`; named constraints map to domain errors.
- Fail closed: an exception inside a security check rejects the request (401, 403 or 503), never lets it through. Only the catalogue cache may fall back to PostgreSQL.
- No bare `except`, no `except Exception` outside the last-resort handlers, no `pass` or default return in an `except` that guards a security or money decision.
- Celery: domain errors end the task without retry; only `retryable=True` and listed transient errors are in `autoretry_for`; `task_acks_on_failure_or_timeout=False` so final failures reach `dead_letter` (dropped on `periodic`, ADR 0018).
- Same answer where a difference would leak (404 for not-yours, one `invalid_signature`, one `unauthenticated`, one `ticket_invalid`); the real reason goes to the log.

## Tests that ship with the change

- The endpoint or task test asserts the exact `code` and the audit events through `InMemoryAuditTrail`.
- New event names and codes keep `tests/logging/` and `tests/unit/test_errors_registry.py` green.
- `uv run pytest -q -m logging` and the security tests stay green; repair the code, never the assertion.
