# 15 · Errors and exception handling

How TicketLab raises, translates, answers and logs errors. Every failure a client can act on has its
own stable `code`; nothing internal ever reaches the client. The wire format summary is in
`06-api.md`; how each error is logged is in `14-logging.md`; the controls are S-27, S-16 and, for
`identity_conflict`, S-28 in `11-security.md`.

## References

| Reference | Used for |
| --- | --- |
| RFC 9457 "Problem Details for HTTP APIs" (obsoletes RFC 7807) | Body shape, `application/problem+json`, extension members |
| RFC 9110 "HTTP Semantics" | Status code meaning, `Retry-After` |
| RFC 6750 section 3 | `WWW-Authenticate: Bearer` on 401 |
| RFC 6585 | 429 Too Many Requests |
| IETF draft "The Idempotency-Key HTTP Header Field" (draft-ietf-httpapi-idempotency-key-header) | 400 when the key is missing, 422 when a key is reused with a different request; a draft, used as a reference model |
| OWASP ASVS 5.0 section 16.5 | 16.5.1 generic messages, 16.5.2 safe degradation, 16.5.3 fail closed, 16.5.4 last-resort handler |
| OWASP Top 10:2025 A10 "Mishandling of Exceptional Conditions"; OWASP Error Handling Cheat Sheet | Failing open, swallowed errors, leaked internals |
| CWE-209, CWE-755, CWE-390, CWE-636 | Error messages with sensitive information; improper handling of exceptional conditions; error detected without action; not failing securely |

## Principles

1. **Specific and stable codes.** Each distinct situation the client handles differently has its own
   `code` (`snake_case`, English). Codes are part of the API contract: they appear in the OpenAPI
   document as an enum, are never renamed without an ADR, and the frontend branches on `code` and
   `status`, never on `title` or `detail`.
2. **English, generic, safe text.** `title` is fixed per code. `detail` is optional and is rendered
   from a fixed English template with allow-listed parameters (ids, quantities, limits). Never
   `str(exc)`, SQL, stack traces, file paths, library or version names, hostnames, constraint names,
   secrets, other users' data or echoed input (ASVS 16.5.1, CWE-209). Spanish user-facing copy is
   chosen by the frontend from `code`.
3. **Same answer where the difference would leak.** 404 for resources the caller may not see; the
   same 202 for door staff whether the email exists; one `invalid_signature` for stale and wrong
   webhook signatures; one `unauthenticated` for missing, expired and invalid tokens; one
   `ticket_invalid` for every QR signature or claim failure; from iteration 2, one generic
   `rejected` status for every failed DNI verification, including a DNI already bound to another
   account (S-29). The real reason goes to the log only.
4. **Fail closed** (ASVS 16.5.3, CWE-636). An error inside authentication, authorisation, origin
   check, rate limiting, idempotency, signature or amount verification rejects the request. Redis
   unreachable during rate limiting answers 503; it never skips the limit. A payment is never
   confirmed while any check is in doubt.
5. **Degrade only where it is safe** (ASVS 16.5.2). The catalogue cache falls back to PostgreSQL
   when Redis fails; a failing dependency answers 503 only on the endpoints that need it (search
   without OpenSearch, notifications without DynamoDB). Security controls never degrade.
6. **Translate at the boundary.** Adapters and repositories catch driver errors (`asyncpg`,
   `redis`, `kombu`, `botocore`, `opensearch-py`) and raise TicketLab exceptions; driver
   types never reach services or routers. Repositories map named constraints to domain errors
   (`uq_reservations_buyer_event_held` → `ReservationAlreadyActive`,
   `uq_reservations_buyer_idempotency_key` → `IdempotencyKeyReused`, `uq_users_issuer_identity` and the
   `users.email` unique → `IdentityConflict`, `uq_payments_reservation_pending` is
   not mapped: checkout looks for the existing payment under the reservation lock, so a violation is
   a bug; from iteration 2, `uq_reservations_admission_jti` → `AdmissionRequired` (a replayed
   admission token), `uq_identity_verifications_user_pending` → `IdentityVerificationPending`
   and, inside `process_identity_result`, `uq_users_dni_hash` → verification `REJECTED` with reason
   `dni_already_bound`); an unmapped integrity error is a bug and becomes `internal_error`.
7. **Handle or raise, never both, never swallow.** No bare `except`, no `except Exception: pass`,
   no `except` that returns a default value for a security decision (CWE-390). Catch the narrowest
   type; re-raise with `raise ... from exc` to keep the cause for the logs. The one exception is
   `commit.outcome_unknown`, which is recorded while the error or the cancellation goes on
   (`14-logging.md`, "Log once").
8. **One last-resort handler per process** (ASVS 16.5.4): the generic API handler, Celery's
   `task_failure` signal and the Lambda wrapper. They log the full error once and return or record
   a generic outcome; the process keeps running.

## Exception hierarchy

Base classes in `app/domain/errors.py` (pure Python, no FastAPI import) and
`app/infrastructure/errors.py`. Each concrete class declares its metadata as class attributes, and
the single handler in `app/api/errors.py` reads them (open/closed, `10-design.md`).

```python
class TicketLabError(Exception):
    code: ClassVar[str]
    http_status: ClassVar[int]
    title: ClassVar[str]                      # fixed English title
    detail_template: ClassVar[str | None] = None
    log_event: ClassVar[str | None]           # event name from 14-logging.md; None = access line only
    log_level: ClassVar[LogLevelName]         # "info" | "warning" | "error" | "critical", per family below
    retryable: ClassVar[bool] = False         # Celery autoretry only when True

    def __init__(self, *, params: Mapping[str, str | int] | None = None,
                 log_context: Mapping[str, str | int] | None = None) -> None: ...
```

`params` fill `detail_template` and go to the client; `log_context` goes only to the log and still
passes the log allow-list. Neither may hold personal data, tokens or user-written text.

`log_event = None` is allowed only for `NotFound` and the `RequestError` classes behind
`malformed_request`, `idempotency_key_required`, `method_not_allowed`, `payload_too_large` and
`unsupported_media_type`, a list pinned by `test_errors_registry.py`; never for `AccessError` or
`InfrastructureError`. A class whose event is an `AuditAction` also declares its `operation`
(`14-logging.md`), which the raiser may override when one class serves several operations.

```
TicketLabError
├── DomainError                 expected business outcome            INFO,    outcome=failure
│   ├── NotFound                 404
│   ├── Conflict                 409
│   └── RuleViolation            422
├── AccessError                 security-relevant refusal             WARNING, outcome=failure, audited
│   ├── Unauthenticated          401   + WWW-Authenticate
│   ├── Forbidden                403
│   ├── InvalidSignature         401
│   └── RateLimited              429   + Retry-After
├── RequestError                protocol errors raised by the API layer  INFO
└── InfrastructureError         unexpected; never shown in detail     ERROR,   outcome=error
    ├── DependencyUnavailable    503   retryable=True, Retry-After: 5
    │   └── CommitOutcomeUnknown       same code and answer; COMMIT was sent and never answered
    ├── IntegrationError         500   a dependency answered something impossible
    ├── TransactionAborted       500   PostgreSQL 40P01 or 40001; retryable=True (Celery only)
    └── ConfigurationError       —     raised at startup; config.invalid at CRITICAL, exit 78
```

`InfrastructureError`, `DependencyUnavailable` and `CommitOutcomeUnknown` live in `app/ports/errors.py`,
because they are part of the ports' contract; the rest of that branch lives in `app/infrastructure/errors.py`, which
no service imports (ADR 0015). Every other class lives in `app/domain/errors.py`.

`CommitOutcomeUnknown` applies only from the moment COMMIT is sent: a lost connection, a timeout or an
SQLSTATE of class 08, 57 or 58 at that point leaves the change stored or not. An error in an earlier
statement, `57014` (`statement_timeout`) and a lost connection included, stored nothing and is a plain
`DependencyUnavailable`; so is a COMMIT refused with class 53. Every use case gets it, because they
share `SqlTransactions`. A caller must not undo what it did outside the transaction. The client sees
the same 503; `exc_type` in the log tells them apart. When the transaction had something to store,
`audited_change` also records `commit.outcome_unknown` (`14-logging.md`), and does the same when the
request is cancelled during COMMIT.

`InvalidReservationTransition` (raised by `Reservation`) is a `Conflict` with code
`reservation_not_held`. An illegal `Payment` transition is a bug, not an outcome, and no client can
cause it: it raises `RuntimeError`, so the transaction rolls back and the task fails instead of ending
as if nothing had happened. Any other exception is `internal_error`.

## Catalogue

Titles are the exact `title` strings. "Client action" is what the frontend does; Spanish copy lives
in the frontend.

### API (`/api/v1`)

| Code | Status | Class | Title | When | Client action |
| --- | --- | --- | --- | --- | --- |
| `malformed_request` | 400 | RequestError | Malformed request | Body is not valid JSON, a required header is not parseable (a malformed `Idempotency-Key` is 422 `validation_error`), or `Host` is not a trusted host (S-15) | Bug report |
| `idempotency_key_required` | 400 | RequestError | Idempotency-Key header required | `POST /reservations` without the header | Bug report |
| `unauthenticated` | 401 | Unauthenticated | Authentication required | Missing, expired or invalid session token, a token without a verified `email` claim, or a `sub` that is empty or longer than 255 characters | Refresh the session, then retry once |
| `invalid_signature` | 401 | InvalidSignature | Invalid signature | Webhook HMAC mismatch or stale timestamp (S-03) | Gateway only |
| `forbidden` | 403 | Forbidden | Not allowed | Role missing; invalid `X-Origin-Verify` (S-01); in `aws`, a rate-limited route without a parseable `CloudFront-Viewer-Address` | Show "no permission" |
| `identity_conflict` | 403 | Forbidden | Account cannot be linked | The token's email or canonical identity already belongs to another (`iss`, `sub`) (F0, S-22, S-28) | Show "contact support" with the `request_id`; do not retry |
| `not_found` | 404 | NotFound | Resource not found | Unknown resource, one the caller may not see, or unknown route | Show "not found" |
| `method_not_allowed` | 405 | RequestError | Method not allowed | Route exists, method does not | Bug report |
| `payload_too_large` | 413 | RequestError | Request body too large | Body over 64 KB (uploads go to S3, never through the API) | Bug report |
| `unsupported_media_type` | 415 | RequestError | Unsupported media type | Body sent with a `Content-Type` other than `application/json` | Bug report |
| `validation_error` | 422 | RequestError | Invalid request | Pydantic validation, or a bound the service checks (event dates, more than 10 ticket types or 20 door staff per event); `errors` lists fields | Highlight fields |
| `stock_unavailable` | 409 | Conflict | Not enough tickets available | Capacity check failed (F1) | Refresh availability |
| `reservation_already_active` | 409 | Conflict | Active reservation exists | Buyer already holds a `HELD` reservation for the event | Go to checkout |
| `reservation_not_held` | 409 | Conflict | Reservation is no longer active | Checkout on `CONFIRMED`, `EXPIRED` or `CANCELLED`; cancel on `CONFIRMED` or `EXPIRED` | Reload reservation |
| `reservation_expired` | 409 | Conflict | Reservation expired | Still `HELD` but `now >= expires_at` (before the expiry task runs) | Show expired state |
| `event_not_on_sale` | 409 | Conflict | Event is not on sale | An event buyers can see: before `on_sale_at`, already started, or cancelled. A `DRAFT` answers `unknown_ticket_type` | Show message |
| `event_not_editable` | 409 | Conflict | Event cannot be changed in its current state | Ticket types created or deleted outside `DRAFT`; `starts_at` or `on_sale_at` after publishing; any change on `CANCELLED` | Show message |
| `ticket_not_ready` | 409 | Conflict | Ticket is still being generated | Download while `PENDING_PDF` | Keep polling |
| `payment_not_pending` | 409 | Conflict | Payment already processed | Fake gateway decision on a non-`PENDING` payment | Reload |
| `ticket_limit_exceeded` | 422 | RuleViolation | Ticket limit exceeded | More than 6 per identity and event, counting `HELD` and `CONFIRMED` reservations | Reduce quantity |
| `event_not_publishable` | 422 | RuleViolation | Event cannot be published | Not `DRAFT`, no ticket types or past `starts_at`; from iteration 2, a queued event whose identity cutoff has passed (`identity_cutoff_passed`); `errors` lists every reason that applies (`not_draft`, `no_ticket_types`, `starts_at_past`) | Fix the event |
| `unknown_ticket_type` | 422 | RuleViolation | Unknown ticket type for this event | Item references a ticket type of another event or none; unknown event; `DRAFT` event, with the same body | Reload event |
| `invalid_upload` | 422 | RuleViolation | Invalid upload | Poster is not a real JPEG or PNG, or exceeds 5 MB (S-07) | Choose another file |
| `idempotency_key_reused` | 422 | RuleViolation | Idempotency-Key reused with a different request | Same key, different `idempotency_fingerprint` (F1) | New key |
| `rate_limited` | 429 | RateLimited | Too many requests | GCRA bucket full (S-05) | Wait `retry_after_s` |
| `reservation_cooldown` | 429 | RateLimited | Reservations paused for this event | Abandonment penalty active (S-23) | Show remaining time |
| `internal_error` | 500 | — | Internal error | Anything unexpected | Generic message with `request_id` |
| `service_unavailable` | 503 | DependencyUnavailable | Service temporarily unavailable | A dependency needed by this endpoint is down, or the payment gateway is switched off (checkout, F2 step 1) | Retry after `retry_after_s` |
| `admission_required` (iteration 2) | 403 | Forbidden | Admission required | Queued event without a valid, unused admission token: missing, foreign, expired, superseded by a rejoin, or already carried by a reservation (including a concurrent replay caught by `uq_reservations_admission_jti`) | Join the queue, or follow the `/queue/me` status |
| `human_verification_required` (iteration 2) | 403 | Forbidden | Human verification required | Risk score needs a fresh Turnstile token | Show Turnstile |
| `identity_verification_required` (iteration 2) | 403 | Forbidden | Identity verification required | Queued event (join or reservation) and the caller has no verified DNI (S-29) | Go to `/me/identity` |
| `identity_verified_too_late` (iteration 2) | 403 | Forbidden | Identity verified after the cutoff | Queued event and the caller's DNI was verified after `on_sale_at - identity_lead_hours`; extension `cutoff_at` (S-21) | Show the cutoff date; do not retry |
| `identity_verification_pending` (iteration 2) | 409 | Conflict | Identity verification in progress | Starting a verification while one is `PENDING` (F9) | Show the pending verification |
| `identity_already_verified` (iteration 2) | 409 | Conflict | Identity already verified | Starting a verification after one was approved; the DNI is immutable (S-29) | Show the verified state |
| `identity_verification_not_pending` (iteration 2) | 409 | Conflict | Identity verification already decided | Fake identity provider decision on a verification that is not `PENDING` | Reload |

### Door check-in Lambda (`POST /checkin`)

Success keeps the shape in `04-flows.md` (`200 {"result": "valid", "ticket_id", "scanned_at"}`).
Failures use problem details with these codes; `result` is kept as an extension so the scanner can
switch on either.

| Code | Status | Title | When |
| --- | --- | --- | --- |
| `forbidden` | 403 | Not allowed | Missing or wrong `X-Origin-Verify` |
| `not_assigned` | 403 | Not assigned to this event | No `door_access` item for (`event_id`, token `sub`) (S-02) |
| `ticket_invalid` | 422 | Invalid ticket | Signature, algorithm, `typ`, `iss`, `aud` or `exp` check failed (one code for all) |
| `ticket_wrong_event` | 422 | Ticket belongs to another event | Signature valid but `evt != event_id` |
| `already_checked_in` | 409 | Ticket already used | Conditional write failed; extension `scanned_at` |
| `ticket_revoked` | 409 | Ticket revoked | `REVOKED` item (iteration 2) |
| `internal_error` | 500 | Internal error | Unexpected failure |

`ticket_wrong_event` is only returned after the signature verified, so it reveals nothing to a
forger.

## Response format

```http
HTTP/1.1 409 Conflict
Content-Type: application/problem+json
Cache-Control: no-store
X-Request-ID: 019a4b7e-6c1d-7f3a-9b2e-5d8c4a1f0e77

{
  "type": "https://ticketlab.dev/errors/stock_unavailable",
  "title": "Not enough tickets available",
  "status": 409,
  "code": "stock_unavailable",
  "request_id": "019a4b7e-6c1d-7f3a-9b2e-5d8c4a1f0e77"
}
```

- `type` is `https://ticketlab.dev/errors/<code>` (identifier; it does not need to resolve).
- `errors` is present only for `validation_error` and `event_not_publishable`. Each item is
  `{"field": "items[0].quantity", "code": "less_than_equal", "message": "Input should be less than or equal to 6"}`:
  Pydantic's `loc`, `type` and `msg`, never its `input` or `ctx`. Custom validators raise messages
  without the offending value.
- Extensions: `retry_after_s` with 429 and 503 (also in the `Retry-After` header); `scanned_at` and
  `result` in `/checkin` failures; `cutoff_at` (ISO 8601 UTC) with `identity_verified_too_late`
  (iteration 2).
- Headers: `Cache-Control: no-store` on every error; `Allow` on 405; `WWW-Authenticate: Bearer` on 401 without a
  token and `WWW-Authenticate: Bearer error="invalid_token"` on 401 with a rejected token
  (RFC 6750); `Retry-After` on 429 and 503.
- `500` and `503` bodies carry only `type`, `title`, `status`, `code` and `request_id`, plus the
  `retry_after_s` extension on 503.
- The OpenAPI document declares a `Problem` schema whose `code` is an enum generated from the
  exception registry, and every route lists its error statuses in `responses=`, so the generated
  TypeScript types give the frontend a typed `code` union.

## Handler pipeline (`app/api/errors.py`)

| Exception | Answer | Logged as |
| --- | --- | --- |
| `DomainError` | From class attributes | Audit event of the action (`reservation.rejected`, `event.publish_rejected`, ...) at INFO |
| `AccessError` | From class attributes | Its security event at WARNING (`authz.denied`, `rate_limit.exceeded`, ...); `auth.token_rejected` level per `14-logging.md` |
| `RequestValidationError` | `validation_error` | `input.validation_failed` at INFO, field names only |
| Starlette `HTTPException` 404 / 405, JSON decode errors, body size, media type | `not_found`, `method_not_allowed`, `malformed_request`, `payload_too_large`, `unsupported_media_type` | Access line only |
| `DependencyUnavailable` | `service_unavailable` | `dependency.unavailable` at ERROR, no stack trace. For `CommitOutcomeUnknown` the service has also recorded `commit.outcome_unknown` if there was a change to store |
| `TransactionAborted` | `internal_error`, never retried by the API | `error.unhandled` at ERROR with stack trace (redacted) |
| Any other `Exception` | `internal_error` | `error.unhandled` at ERROR with stack trace (redacted) |

A service may absorb a `DependencyUnavailable` only when its use case has already committed and
`04-flows.md` says the work is recovered later (publish and the `stock:*` keys, F5; the enqueue
after a reservation and the Redis release after an expiry, F1; the enqueue after a payment decision
is stored, F2 step 4). The one exception is releasing Redis
units after a refused reservation: if that release fails, the refusal is still the answer. The service
then calls `FailureLog.handled(error)`, which writes the line of the table above exactly once, and answers
as if it had not happened. `FailureLog` takes only an `InfrastructureError`: it is never a general logger, and an error
that is raised never goes through it.

The handler never raises. If rendering the problem fails, it returns a minimal static 500 body.
Exceptions raised in a middleware never reach FastAPI's handlers, so middlewares record and render
through the same shared function (`error_response`). `BodyGuardMiddleware` answers 413 and 415
before routing. An `HTTPException` with any status not listed above is a bug and becomes
`internal_error`.
Each handled error produces exactly one log line at WARNING or above, plus the access line.
`commit.outcome_unknown` does not break this rule: it is the audit event of the change, in place of
its success event, and the error still has its one line.

Ownership failures answer 404, but the service still knows the object exists, so it records
`authz.denied` (`reason=not_owner`) for enumeration detection.

## Celery tasks

| Raised in the task | Result | Logged as |
| --- | --- | --- |
| `DomainError`, `AccessError` | Business outcome recorded; task ends normally, no retry | The audit event (`payment.mismatch`, ...). `payment.unknown` and `payment.decision_conflict` are recorded by the service that stores the decision, never raised: the provider still gets its 202. In `process_payment` an `InvalidReservationTransition` is a bug, not an outcome: the last row applies |
| `retryable=True` (`DependencyUnavailable`, `TransactionAborted`) and the transient driver errors listed per task | `autoretry_for`, `retry_backoff=True`, `retry_backoff_max=MAX_COUNTDOWN_S`, `retry_jitter=True`, `max_retries` from `05-async.md` | `task.retry_scheduled` at WARNING; its `outcome=failure` is about the attempt of the task. After an unknown COMMIT the audit event is `commit.outcome_unknown`, and if the change was stored the retry ends as `task.noop` with the same `correlation_id` |
| Nothing: its process died (memory limit, crash) | Sent again after `LOST_PROCESS_DELAY_S`, counted against the same `max_retries`; then as the next row (ADR 0020) | `task.retry_scheduled` with `exc_type` `WorkerLostError`, and one WARNING from the process pool with the signal |
| Out of retries, or any other exception | Message rejected without requeue → `dlx` → `dead_letter`; on `periodic`, which has no dead-letter exchange, it is dropped (ADR 0018) | `task.failed` at ERROR with stack trace (Celery `task_failure` signal) |

PostgreSQL aborts a transaction with SQLSTATE `40P01` (`deadlock_detected`) or `40001`
(`serialization_failure`) to resolve a lock cycle or a serialization conflict; nothing it wrote
was committed. The repository translates both into `TransactionAborted` (principle 6). In every
Celery task it is retryable: the whole task reruns with its normal backoff and `max_retries`,
which is safe because every task is idempotent, so a `process_payment` that loses such a race is
applied on a later attempt instead of leaving an approved payment unconfirmed. In the API it
stays unmapped and is never retried: the lock order in `05-async.md` is designed to rule out
cycles, so a deadlock in a request handler means a bug, and it must surface as 500
`internal_error` with its ERROR log and stack trace rather than be hidden by a retry.

Celery acknowledges failed `acks_late` tasks by default, which would bypass the dead-letter exchange.
`task_acks_on_failure_or_timeout=False` makes a failed task's message be rejected instead, so it
reaches `dead_letter` (`05-async.md`); `tests/integration/test_dead_letter.py` asserts it. Celery
checks that a task's exception survives pickling and otherwise replaces it with a wrapper, so every
`TicketLabError` can be pickled; `exc_type` names the original class either way.

## Lambdas

- A decorator around every handler catches anything unhandled, logs `error.unhandled` with the
  stack and returns `internal_error` (`checkin`) or reports the record as failed
  (`batchItemFailures` in `notifications`), so one bad message never fails the whole batch.
- `pre_signup` raises one generic exception message for every rejection, so Cognito shows the same
  error for duplicates and disposable domains; the reason goes to the log. If DynamoDB or Secrets
  Manager fails it raises too (fail closed: no sign-up without the check).
- `post_confirmation` never raises for a duplicate identity (`identity.duplicate_confirmed`); it
  raises only on unexpected errors, which the API's unique constraint backs up.
- `pre_token` raises a generic exception when the user has no verified email, so Cognito issues no
  token (fail closed); it never returns a token without the `email` claim.
- `search_indexer`: a version conflict is success; any other OpenSearch error is raised so the
  asynchronous invocation is retried (2 retries) and then sent to `ticketlab-indexer-dlq`, which the
  `ticketlab-sqs-dlq` alarm watches. Recovery: re-publish `EventUpdated` for the event (any edit does).

## Frontend

- RTK Query maps `error.data.code` to Spanish messages in one table (`src/api/errorMessages.ts`);
  an unknown code falls back to the generic message.
- Error screens and toasts show "Código de soporte: <request_id>" for 5xx errors, so a user can
  report it and the developer can find the log line.
- 401 triggers one silent session refresh and one retry; never a loop.

## Tests

- `tests/unit/test_errors_registry.py`: every concrete `TicketLabError` subclass has a unique
  `code` (only `internal_error` is shared, by the classes that all render as it), a status from its family, a `title`, a `log_event` from the catalogue in `14-logging.md`,
  a valid `log_level`, and appears in this file's catalogue (doc drift check).
- `tests/api/test_problem_details.py` (the `tests/api/` folder is in the layout of `02-architecture.md`): for each code, status, `Content-Type`, `Cache-Control`,
  `X-Request-ID` and body keys; 500 bodies contain only the five allowed keys; a forced exception
  whose message contains an email and a JWT does not leak either in the body or the log.
- `tests/security/test_s27_*.py`: fail-closed cases (Redis down during rate limiting → 503; token
  verifier raising → 401; signature check raising → 401), generic messages, no driver text in
  bodies.
- Every endpoint test asserts the specific `code`, not just the status.
