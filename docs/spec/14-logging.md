# 14 · Logging, audit and alerting

How TicketLab records what happened, for whom and with what result, without turning the logs into
a second copy of personal data or a source of secrets. This file is the log inventory required by
OWASP ASVS 5.0 requirement 16.1.1. Error responses and the exception model are in `15-errors.md`;
the security controls that depend on this file are S-16, S-26, S-27 and, for identity fields, S-28 in
`11-security.md`.

## Standards and references

TicketLab is an academic project with a simulated payment provider, so none of these regimes apply
legally. They are used as reference models, and every rule below cites the one it comes from.

| Reference | What TicketLab takes from it |
| --- | --- |
| OWASP ASVS 5.0, chapter V16 "Security Logging and Error Handling" (level 2) | Verification checklist: 16.1 inventory, 16.2 metadata, UTC time, common format, sensitive data rules, 16.3 security events, 16.4 log injection and protection, 16.5 error handling |
| OWASP Top 10:2025 A09 "Security Logging and Alerting Failures" | Logging without alerting is of little value: every security event class has a metric and an alarm that emails the owner |
| OWASP Top 10:2025 A10 "Mishandling of Exceptional Conditions" | Fail closed, never swallow errors, one last-resort handler per process (`15-errors.md`) |
| OWASP Logging Cheat Sheet and Logging Vocabulary Cheat Sheet | What to log and what never to log; standard security event names (`authz_fail`, `excess_rate_limit_exceeded`, ...) |
| NIST SP 800-92 (2006) and SP 800-92 Rev. 1 (initial public draft, 2023) | Log management planning: inventory, retention, protection, review |
| ISO/IEC 27001:2022 Annex A 8.15 Logging, 8.16 Monitoring activities, 8.17 Clock synchronisation | Logs are produced, protected and analysed; clocks are synchronised |
| PCI DSS v4.0.1 Requirement 10 | Reference for payment flows only (no card data exists here): 10.2.2 fields per event, 10.3 protection from modification, 10.5.1 retention, 10.6 time synchronisation |
| GDPR (Regulation (EU) 2016/679) Art. 5(1)(c), 5(1)(e), 25 and 32; Argentina Ley 25.326 (arts. 4, 9 and 10) | Data minimisation, storage limitation, privacy by design, security and confidentiality of personal data held in logs |
| RFC 5424 (syslog severities), RFC 3339 (timestamps) | Level names and their meaning; timestamp format |
| CWE-117, CWE-532, CWE-778, CWE-223 | Log injection; sensitive data in logs; insufficient logging; omission of security-relevant information |

## Log streams (inventory, ASVS 16.1.1)

| Stream | Logger name | Produced by | Content | AWS destination | Local destination |
| --- | --- | --- | --- | --- | --- |
| Application | `ticketlab.<module>` | API, workers, Beat | Lifecycle, dependency health, task outcomes, unexpected errors | `/ticketlab/ec2/api`, `/ticketlab/ec2/worker`, `/ticketlab/ec2/beat` | Docker Desktop VM (`json-file`) |
| Access | `ticketlab.access` | API middleware | One line per HTTP request | Same group as the API | Docker Desktop VM (`json-file`) |
| Audit | `ticketlab.audit` | `AuditTrail` port (backend), audit helper (Lambdas) | Business and security actions with the fixed audit schema | Same group as the producer, filtered by `logger` | Docker Desktop VM (`json-file`) |
| Lambda | `ticketlab.lambda.<name>` | Lambda handlers | Same schema as the backend, plus Lambda's own fields | `/aws/lambda/<function>` | Docker Desktop VM through the `api`/`worker` containers that import the handlers; pytest output in tests |
| Infrastructure | RabbitMQ, Redis, PostgreSQL, MinIO, OpenSearch, DynamoDB Local | Containers | Server logs | `/ticketlab/ec2/rabbitmq`, `/ticketlab/ec2/redis` (PostgreSQL is RDS in AWS) | Docker Desktop VM (`json-file`) |
| Edge | API Gateway access log | API Gateway | Request id, route, status, latency, integration and authorizer errors; never headers or the client IP | `/ticketlab/apigw/access` | — |
| Database | RDS `log_statement=ddl` | RDS | Schema changes only (S-11) | RDS console logs | — |
| Account | CloudTrail event history | AWS | Management events (who changed what in the AWS account) | CloudTrail event history: 90 days, no trail and no S3 bucket | — |

Logs go only to the destinations in this table (ASVS 16.2.3). Nothing writes log files inside the
repository, the container filesystem or any folder on the developer's Mac.

CloudTrail event history covers only AWS account activity (console and API calls such as creating a
security group or reading a secret). Application logs (API, workers, Lambdas, audit) live in
CloudWatch Logs; CloudTrail never stores them.

## Levels

Levels follow RFC 5424 semantics. The rule that matters: **WARNING and above always mean "someone
should look at this"**, so an ordinary client mistake is never an ERROR.

| Level | Meaning in TicketLab | Examples |
| --- | --- | --- |
| DEBUG | Developer detail. Allowed only with `runtime=local`; `AwsInfrastructure` refuses to start with `log_level=DEBUG` (fail closed) | Lua script results, cache hits |
| INFO | Normal operation, including every successful business action ("OK" logs) and expected client errors | `reservation.created`, `ticket.issued`, `http.request.completed` with 404 |
| WARNING | Expected failure that can signal abuse or degradation; retries | `authz.denied`, `rate_limit.exceeded`, `webhook.signature_invalid`, `task.retry_scheduled` |
| ERROR | Unexpected failure: unhandled exception, 5xx, task out of retries, dependency down | `error.unhandled`, `task.failed`, `dependency.unavailable` |
| CRITICAL | An invariant is broken or the service cannot work safely | `invariant.violated` (capacity CHECK fired), `config.invalid`, `outbox.backlog_stale` |

### The four outcome classes: OK, failure, error and unknown

Every audit and task line carries `outcome`, which is what the user-facing "info / OK / error"
distinction maps to; `unknown` is for the one case where nobody can tell. Level and outcome are independent: a rejected webhook is `outcome=failure` at
WARNING; a successful payment is `outcome=success` at INFO.

| Outcome | Meaning | Level | Required for |
| --- | --- | --- | --- |
| `success` ("OK") | The action completed and changed state, or was a safe idempotent no-op | INFO | Every state change in the event catalogue below |
| `failure` | The action was refused for a known reason (business rule, authorisation, validation, limit) | INFO or WARNING per the catalogue | Every refused security-relevant action (ASVS 16.3.2, 16.3.3) |
| `error` | The action could not complete because something unexpected happened | ERROR or CRITICAL | Every unhandled exception and every exhausted retry (ASVS 16.3.4) |
| `unknown` | COMMIT was sent and its answer never came: the change may be stored or not. Never reported as a success or a failure | WARNING | Every audited change whose COMMIT has an unknown outcome (`commit.outcome_unknown`) |

Informational lines without an action (startup, dependency recovered, relay batch) have no
`outcome`.

## Line schema

One JSON object per line (ASVS 16.2.4). Keys are `snake_case`. Unknown keys are dropped in `aws` and
fail the test suite (see Implementation).

| Key | Always | Content |
| --- | --- | --- |
| `timestamp` | yes | RFC 3339 UTC with milliseconds and `Z`, from the application clock (ASVS 16.2.2) |
| `level` | yes | `debug`, `info`, `warning`, `error`, `critical` |
| `logger` | yes | `ticketlab.<module>`, `ticketlab.access`, `ticketlab.audit`, `ticketlab.lambda.<name>` |
| `event` | yes | Constant event name from the catalogue; never built from data |
| `service` | yes | `api`, `worker-default`, `worker-payments`, `worker-tickets`, `beat`, `lambda-checkin`, ... |
| `env` | yes | `local` or `aws` |
| `version` | yes | Git commit SHA baked into the image at build time |
| `request_id` | when in a request | UUIDv7 generated by the API for each request; echoed in `X-Request-ID` and in problem details |
| `correlation_id` | when known | The `request_id` that started the chain; carried into Celery headers, outbox rows and EventBridge events |
| `edge_request_id` | when present | API Gateway `$context.requestId`, forwarded as `X-Apigw-Request-Id` (Day 9) to join edge and app logs |
| `actor_type` | audit | `buyer`, `organizer`, `door_staff`, `admin`, `system`, `gateway`, `anonymous` |
| `actor_id` | audit, when authenticated | `users.id` (UUIDv7) resolved from the token (F0 in `04-flows.md`); never the email and never the token's `sub` |
| `subject_hash` | identity events, and `checkin` denials without a `door_access` item | `HMAC-SHA256(identity_pepper, "sub:" + iss + " " + sub)`, first 16 hex characters; lets an investigator match a line to `users.auth_issuer`/`auth_subject` without logging them |
| `action`, `resource_type`, `resource_id`, `outcome`, `reason` | audit | What was attempted (`Operation` enum, for example `event.update`; never an event name), on what, the result and a reason code from a fixed enum (never free text) |
| `security_event` | security events | OWASP Logging Vocabulary name, for example `authz_fail` |
| `ip_hash` | audit and access | `HMAC-SHA256(identity_pepper, "ip:" + client_network)`, first 16 hex characters; `client_network` is defined in "Client network" below and the IP comes from `CloudFront-Viewer-Address`. In `local` the IP is the socket peer. Absent when the address is missing or not trustworthy, such as on `origin.rejected` lines |
| `http_method`, `route`, `status`, `duration_ms`, `response_bytes`, `user_agent` | access | `route` is the full route template, router prefixes included (`/api/v1/reservations/{id}`), never the raw path or query string, and `<unmatched>` when no route matched; `status` is 499 when the client disconnected before any response started (never sent to anyone); `user_agent` truncated to 200 characters |
| `error_code`, `exc_type`, `exc_info` | errors | Problem `code` from `15-errors.md`; exception class name; stack trace only at ERROR and above |
| `task_name`, `task_id`, `queue`, `attempt`, `max_retries`, `countdown_s` | workers | Celery metadata |
| `dependency` | dependency events | `postgres`, `redis`, `rabbitmq`, `opensearch`, `dynamodb`, `s3`, `secrets_manager`, `eventbridge`, `payment_gateway` |

PCI DSS 10.2.2 coverage: user identification (`actor_id`), type of event (`event`, `action`), date
and time (`timestamp`), success, failure or unknown (`outcome`), origination (`ip_hash`, `service`,
`request_id`), affected resource (`resource_type`, `resource_id`).

Example audit line (one line in the real output):

```json
{"timestamp": "2026-11-03T21:14:07.412Z", "level": "warning", "logger": "ticketlab.audit",
 "event": "payment.mismatch", "service": "worker-payments", "env": "aws", "version": "3f2c9e1",
 "correlation_id": "019a4b7e-6c1d-7f3a-9b2e-5d8c4a1f0e77", "actor_type": "gateway",
 "action": "payment.process", "resource_type": "payment", "resource_id": "019a4b7e-71aa-7c02-8e1f-0b9d3c2a4e10",
 "outcome": "failure", "reason": "amount_mismatch",
 "task_name": "process_payment", "task_id": "c1f0...", "attempt": 1}
```

### Client network

The string hashed into `ip_hash`, identical in the backend (`client_network()` in
`app/domain/identity.py`) and in every Lambda, so the same client has the same hash everywhere:

| Client address | `client_network` | Example |
| --- | --- | --- |
| IPv4 | The dotted address, no prefix length | `203.0.113.9` |
| IPv4-mapped IPv6 (`::ffff:0:0/96`) | The embedded IPv4 address, as above | `::ffff:203.0.113.9` → `203.0.113.9` |
| Any other IPv6 | Its /64 network: host bits zero, zone id dropped, RFC 5952 text (lower case, compressed), then `/64` | `2001:0DB8:1:2:a:b:c:d` → `2001:db8:1:2::/64` |

The HMAC input is the UTF-8 text `ip:` followed by that string. In Python it is
`str(ipaddress.IPv6Network((int(address), 64), strict=False))`. Test vectors with the key
`unit-test-pepper-0123456789abcdef`: `203.0.113.9` → `43c157dd5662b187` and `2001:db8:1:2::/64` →
`d92a06ef412e4b39`. Two addresses of one /64 cannot be told apart in the logs (accepted 2026-12-27).

## Data classification for logs (ASVS 16.2.5, CWE-532, GDPR Art. 5(1)(c))

The primary control is an allow-list of keys; pattern redaction is defence in depth.

| Class | Items | Rule |
| --- | --- | --- |
| Never | `Authorization` header and every token (session JWT, ticket QR JWT, admission token, dev token, Turnstile token), `jti`, presigned URLs and POST policies, HMAC signatures and webhook bodies, `X-Origin-Verify`, secrets and DSNs, passwords, `raw_payload`, request and response bodies, query strings, emails, names, event titles, descriptions, search text and any other user-written text, exception messages from database drivers; from iteration 2, national ID numbers (DNI) in any form, including `dni_hash` and `dni_suffix` | Not logged in any form |
| Only as a keyed hash | Client IP (`ip_hash`), JA4 fingerprint, email (as `identity_hash`, first 12 hex characters), `payment_fingerprint`, `Idempotency-Key`, the token's `iss` + `sub` (`subject_hash`) | HMAC with `identity_pepper` and a domain prefix (`ip:`, `ja4:`, `pf:`, `idem:`, `sub:`); never a plain SHA-256 of a low-entropy value |
| Allowed | UUIDs of users, events, ticket types, reservations, payments, tickets (not `jti`); `provider_ref`; status values; quantities and `*_cents` amounts; route templates; error codes; task and queue names; `kid`; durations; counts | Logged as needed |

Additional rules:

- User-written text never enters a log line, because it may hold personal data and is the usual
  vehicle for log injection.
- Database driver errors (for example a unique violation) embed the offending values in their
  message. Repositories translate them into domain exceptions (`15-errors.md`); the original
  message is never logged at INFO or WARNING, and at ERROR it passes through the redaction
  processor like any other text.
- Logging `actor_id` is allowed: a pseudonymous id is needed to answer "who did this"
  (ASVS 16.2.1, PCI DSS 10.2.2) and is not an email or a name. It is always `users.id`; the
  identity provider's `sub` is an external identifier and appears only as `subject_hash` (S-28).

## Log injection (ASVS 16.4.1, CWE-117)

- Event names are constants from the catalogue (`LogEvent` and `AuditAction` enums); a guard test
  rejects any logging call whose first argument is not a `LogEvent.X` or `AuditAction.X` member or
  `LogEvent(<expr>)`. The last form is for the generic error handler, which reads the event from
  the exception class's `log_event`; `test_errors_registry.py` pins every `log_event` to the
  catalogue, and `LogEvent(...)` raises on any other value.
- Values are passed as structured fields, never formatted into the message (`log.info("reservation.created", reservation_id=rid)`, never f-strings or `%` formatting).
- The JSON renderer escapes control characters. The `sanitize` processor also escapes C0 control
  characters (CR and LF included), DEL, C1 controls (`U+0080`–`U+009F`, `NEL` included) and the
  line and paragraph separators `U+2028`/`U+2029` as visible text (`\x0d`, `\u2028`) in every string
  value, and truncates strings to 256 characters (`exc_info` to 8192, keeping the tail, where the
  innermost frame and the exception message are), so the local console renderer is safe too. A
  rendered line longer than 15,000 characters is replaced by the minimal line below, so a full line
  stays below 16 KB (Docker splits longer lines).

## Correlation

1. A pure ASGI middleware, `RequestContextMiddleware`, is the outermost layer of the app. It
   generates `request_id` (UUIDv7 through `new_id()`), binds it with
   `structlog.contextvars.bind_contextvars`, and sets `X-Request-ID` on every response, including
   errors and unknown routes. An incoming `X-Request-ID` is never trusted as `request_id`; an
   incoming `X-Apigw-Request-Id` matching `^[A-Za-z0-9=-]{1,64}$` is logged as `edge_request_id`.
2. `ClientAddressMiddleware` binds `ip_hash` after the origin check. The authentication step of the
   dependency chain (`06-api.md`)
   binds `actor_id` (`users.id`) and `actor_type` once the caller is resolved or provisioned (F0).
   The `checkin` Lambda binds `actor_id` from the `staff_id` of the `door_access` item.
3. Celery: `CeleryTaskDispatcher` writes the header `ticketlab_correlation_id` with the bound
   `correlation_id`, or the `request_id` when there is none (never in task arguments, which stay IDs
   only). It is not called `correlation_id` because Celery hides a header with that name behind its
   own task id; ours survives retries (ADR 0015). `task_prerun` clears the context and binds it as
   `correlation_id`, or a new id when the header is missing or not a UUID, together with `task_name`,
   `task_id`, `queue`, `attempt` (1 on the first run) and `max_retries`; `task_postrun` clears the
   context. Celery handles a lost process in its main process, where nothing is bound, so
   `task.retry_scheduled` and `task.failed` take the same fields from the message; a lost Beat task has
   no `correlation_id`, because its message carries none (ADR 0020). When a retry cannot be published after an
   exception, Celery reports the failure from its main process without the request: that `task.failed` carries only
   `task_name` and `task_id`.
4. Outbox: `outbox_events.correlation_id` is written in the same transaction as the state change;
   `relay_outbox` copies it into the EventBridge `Detail` (`03-domain.md`). Lambdas bind it from the
   event; `checkin` uses the API Gateway `requestContext.requestId`.
5. Beat-triggered work (relay, reconciliation, sweep) starts a new `correlation_id` per run; an
   `expire_reservation` enqueued at reservation time keeps the reservation request's `correlation_id`.

## Event catalogue

Names are `<area>.<subject>_<verb>` or `<area>.<past_tense_verb>`, stable and in English. A new
event is added here and to the enum in the same change. `sec` is the OWASP Logging Vocabulary name
carried in `security_event`; TicketLab adopts the vocabulary's names but not its levels, so that
WARNING keeps its meaning.

### Application and system

| Event | Level | Outcome | When |
| --- | --- | --- | --- |
| `app.started` (sec `sys_startup`) | INFO | — | Process ready; logs `service`, `env`, `version`, `adapter_family` (`local` or `aws`); never configuration values |
| `app.stopped` (sec `sys_shutdown`) | INFO | — | Graceful shutdown |
| `config.invalid` | CRITICAL | error | Missing or contradictory settings; `fields` (setting names) and `types` (validation error types), or a `reason` code, never values; the process exits with status 78, `EX_CONFIG` (fail closed). The line is written directly as JSON by logger `ticketlab.startup`, through the same redaction and escaping, whatever the configured format |
| `dependency.unavailable` | ERROR | error | A dependency times out or refuses connections, or the payment gateway is switched off (`fake_gateway_enabled`, F2 step 1); field `dependency` |
| `dependency.recovered` | INFO | — | First success after `dependency.unavailable` |
| `http.request.completed` | INFO | — | Access line for every request except the two health routes (`/api/v1/health`, `/api/v1/health/ready`), excluded by matched route template, never by path prefix |
| `error.unhandled` | ERROR | error | Last-resort API handler; stack trace included (`15-errors.md`) |
| `invariant.violated` | CRITICAL | error | A safety net fired: capacity CHECK, a terminal state changed, signing key missing |

### Business actions (audit, `ticketlab.audit`)

| Event | Level | Outcome | Flow and notes |
| --- | --- | --- | --- |
| `user.provisioned` (sec `user_created`) | INFO | success | First authenticated request of a new (`iss`, `sub`) (F0); `actor_id` is the new `users.id`, plus `subject_hash` |
| `user.identity_conflict` | WARNING | failure | The token's email already belongs to another (`iss`, `sub`); accounts are never linked by email; `subject_hash` and `identity_hash`, never the email (S-28) |
| `user.email_mismatch` | WARNING | failure | Known (`iss`, `sub`) whose token email differs from the stored one; the stored email and `identity_hash` are kept (S-28) |
| `token.claims_added` | INFO | success | `pre_token` added `email` and `email_verified` to an access token; `trigger_source`, never the email |
| `token.claims_missing` | WARNING | failure | `pre_token` found no verified email; the token is not issued (fail closed) |
| `event.created`, `event.updated`, `ticket_type.created`, `ticket_type.deleted` | INFO | success | CU-02 |
| `event.change_rejected` | INFO | failure | An edit, or a ticket type created or deleted, that the event's status does not allow (`event_not_editable`); `reason` `schedule_locked`, `ticket_types_locked` or `event_cancelled` |
| `event.published` | INFO | success | CU-04 |
| `event.publish_rejected` | INFO | failure | Not `DRAFT`, no ticket types or past `starts_at`; `reason` is the first that applies of `not_draft`, `no_ticket_types`, `starts_at_past` |
| `poster.upload_requested` | INFO | success | Presigned POST issued (never the policy) |
| `poster.stored` (sec `upload_stored`) | INFO | success | Magic bytes valid |
| `poster.rejected` (sec `upload_validation`) | WARNING | failure | Not JPEG or PNG, or too large; object deleted (S-07) |
| `door_staff.granted`, `door_staff.revoked` (sec `authz_change`) | INFO | success | CU-15; `resource_id` is the event id; the email is never logged |
| `reservation.created` | INFO | success | F1; `quantity` (units in total) and `total_cents` |
| `reservation.replayed` | INFO | success | Same `Idempotency-Key` and same request: stored reservation returned |
| `reservation.rejected` | INFO | failure | `stock_unavailable`, `reservation_already_active`, `ticket_limit_exceeded`, `event_not_on_sale`, `unknown_ticket_type` in `reason`; `reservation_not_held` with `action` `reservation.cancel` when the buyer cancels one that is `CONFIRMED` or `EXPIRED`; `reservation_not_held` or `reservation_expired` with `action` `payment.checkout` when a checkout is refused |
| `reservation.cancelled` | INFO | success | Buyer cancels; counts as an abandonment (S-23). Once per reservation: repeating the `DELETE` changes nothing and writes no second event, only its access line |
| `reservation.expired` | INFO | success | `expire_reservation` |
| `reservation.confirmed` | INFO | success | `process_payment` |
| `payment.checkout_started` | INFO | success | F2 step 1; `replayed=true` when the existing `PENDING` payment is returned |
| `payment.webhook_accepted` | INFO | success | The decision is stored (F2 step 4). It does not say that the task was enqueued: a failure there is its own `dependency.unavailable` |
| `payment.approved`, `payment.rejected`, `payment.refunded` | INFO | success | Gateway outcome applied; a refund carries its `refund_reason` in `reason` |
| `payment.decision_conflict` | WARNING | failure | The provider sent a decision different from the one stored; the first one wins (ADR 0019) |
| `payment.unknown` | WARNING | failure | `provider_ref` not found; field `provider_ref`, logged only after it parses as a UUID |
| `payment.mismatch` | WARNING | failure | Approved amount or currency differs (S-03); the payment is refunded, so `payment.refunded` follows |
| `payment.limit_exceeded` | WARNING | failure | Per payment method limit (S-22); the payment is refunded, so `payment.refunded` follows |
| `ticket.issued` | INFO | success | PDF stored |
| `ticket.download_url_issued` (sec `sensitive_read`) | INFO | success | CU-09; never the URL |
| `checkin.accepted` | INFO | success | F4 |
| `checkin.duplicate` | WARNING | failure | Second scan of the same ticket; can mean a copied QR |
| `checkin.revoked` | WARNING | failure | Revoked ticket presented (iteration 2) |
| `checkin.ticket_invalid` | WARNING | failure | Signature or claims invalid, or wrong event; `reason` |
| `identity.rejected` | WARNING | failure | `pre_signup`: identity already registered or disposable domain; `reason`; never the email |
| `identity.registered` | INFO | success | `post_confirmation` wrote the `identities` item after the email was verified; `identity_hash` only |
| `identity.duplicate_confirmed` | WARNING | failure | `post_confirmation` found the identity already registered (race between two variants of one email); the API refuses the second account at provisioning |
| `identity.verification_started` | INFO | success | Iteration 2, F9 step 2; `resource_id` is the verification id; never the DNI, `dni_hash` or `dni_suffix` |
| `identity.webhook_accepted` | INFO | success | Iteration 2, F9 step 5: identity webhook signature valid, task enqueued |
| `identity.verified` | INFO | success | Iteration 2, F9 step 6: DNI bound to the account |
| `identity.verification_rejected` | WARNING | failure | Iteration 2, F9 step 6; `reason` `mismatch`, `unreadable` or `dni_already_bound` (internal only, the user sees a generic rejection). Distinct from `identity.rejected`, which is the `pre_signup` email check |
| `identity.verification_unknown` | WARNING | failure | Iteration 2: identity webhook for an unknown `provider_ref` |
| `queue.joined` | INFO | success | Iteration 2, F8 step 3; field `late` (`true` when `joined_at >= on_sale_at`); never a position |
| `queue.rejoined` | INFO | success | Iteration 2, F8 step 9: an unused admission token expired, the identity moved to the back and its entry's admission columns were cleared |
| `admission.issued` | INFO | success | Iteration 2, F8 step 7: the first admission token of a queue entry was issued; never the token or its `jti` |
| `queue.drawn` | INFO | success | Iteration 2, F8 step 4; `actor_type` `system`, `resource_id` the event id, `count` |
| `commit.outcome_unknown` | WARNING | unknown | Any operation above that stores a change, when its COMMIT was sent and never answered, or the request was cancelled while waiting (`CommitOutcomeUnknown`, `15-errors.md`). It takes the place of the success event. `action` says what was attempted; the actor and the resource are those of the success event (the first one, if there are several), and of its own fields only `subject_hash` is kept, from a fixed list. Nothing is recorded when there was nothing to store. After `user.provision` the `users.id` may not exist: `subject_hash` links the attempts. Not to be confused with `payment.unknown`, which is a `failure` |
| `role.granted` (sec `privilege_permissions_changed`) | WARNING | success | `scripts/grant_organizer.py`; WARNING on purpose, privilege changes are always reviewed |

### Security failures (audit)

| Event | Level | Outcome | When |
| --- | --- | --- | --- |
| `auth.token_rejected` | INFO when `reason` is `missing` or `expired`; WARNING for `signature`, `algorithm`, `claims`, `token_use`, `email_claim`, `subject_format` | failure | `TokenVerifier` refused a token (ASVS 16.3.1). Login itself is Cognito's and is not logged by the API |
| `authz.denied` (sec `authz_fail`) | WARNING | failure | `reason` `role_missing`; `not_owner` when the object exists and belongs to someone else (the client still gets 404); `client_address_missing` when a request in `aws` has no usable `CloudFront-Viewer-Address`; `checkin` without `door_access` (ASVS 16.3.2) |
| `origin.rejected` | WARNING | failure | `reason` `missing` or `mismatch`: `X-Origin-Verify` absent, wrong or repeated (S-01) |
| `webhook.signature_invalid` | WARNING | failure | `reason` `stale` or `mismatch`; field `webhook` (`payments`, or `identity` from iteration 2); the client sees only `invalid_signature` (S-03, S-29) |
| `rate_limit.exceeded` (sec `excess_rate_limit_exceeded`) | WARNING | failure | GCRA bucket full; field `bucket` = `identity` or `ip` (S-05) |
| `abandonment.blocked` | WARNING | failure | S-23 penalty active |
| `idempotency.key_reused` | WARNING | failure | Same key, different request (`15-errors.md`) |
| `input.validation_failed` (sec `input_validation_fail`) | INFO | failure | 422; field names only, never values; a key the client made up is logged as `<extra>` |
| `admission.rejected`, `risk.scored`, `human_verification.failed` | WARNING (`risk.scored` INFO below threshold) | failure / success | Iteration 2 (S-21, S-24, S-25); signals as hashes; `admission.rejected` reasons include `identity_unverified`, `identity_verified_too_late` (S-29), `token_used`, `token_expired` and `token_superseded` |

### Workers and events

| Event | Level | Outcome | When |
| --- | --- | --- | --- |
| `task.succeeded` | INFO | success | Task finished and changed state; `duration_ms` |
| `task.noop` | INFO | success | Idempotency guard: already processed, not `HELD`, not `PENDING_PDF`; also a reservation that is not due yet and was sent again |
| `task.retry_scheduled` | WARNING | failure | Transient error, or the process died (`exc_type` is `WorkerLostError`); `attempt`, `countdown_s`, `exc_type` |
| `task.failed` | ERROR | error | Out of retries or non-retryable unexpected error; message dead-lettered, or dropped on `periodic`, where the next run replaces it (`05-async.md`) |
| `outbox.relayed` | INFO | success | Only when the batch was not empty; `count` |
| `outbox.publish_failed` | ERROR | error | `attempts` increased |
| `outbox.backlog_stale` | CRITICAL | error | Oldest unpublished row older than 5 minutes |
| `stock.drift_corrected` | WARNING | success | `reconcile_stock` changed a Redis counter; `ticket_type_id`, `delta` (units added, or removed if negative). `+n` followed by `-n` means work in flight, not drift (ADR 0017) |
| `queue.cache_rebuilt` | WARNING | success | Iteration 2: `queue_drawn_at` was set but `wr:{event_id}:drawn` was missing (Redis restarted, or the draw died after committing), so the sorted set was rebuilt from `queue_entries` (F8); `count` |
| `reservation.sweep_enqueued` | INFO | success | `sweep_expired_reservations` found overdue `HELD` rows; `count` sent to the broker (only when not zero). A non-zero count means timer messages are being lost or delayed |
| `payment.sweep_enqueued` | INFO | success | `sweep_unapplied_payments` found `PENDING` payments whose stored decision was not applied; `count` sent to the broker (only when not zero) |
| `event.schema_invalid` | WARNING | failure | Lambda received an event with the wrong `source` or detail schema (S-13) |
| `notification.stored`, `notification.duplicate` | INFO | success | `notifications` Lambda |
| `search.indexed`, `search.version_conflict` | INFO | success | `search_indexer`; a version conflict is success (S-13) |

## Implementation

### Backend (API, workers, Beat)

- Library: `structlog` on top of the standard `logging` module (floor in `13-runtime.md`; decision
  in ADR 0009). Configuration lives in `app/infrastructure/logging/` and runs once: in the FastAPI
  app factory and in Celery's `setup_logging` signal, with `worker_hijack_root_logger=False`.
- Processor chain, in two stages. In the caller, in order: `merge_contextvars` → `filter_by_level`
  → `add_log_level` → `add_logger_name` → `add_timestamp` (RFC 3339 UTC with milliseconds and `Z`;
  structlog's `TimeStamper` gives microseconds) → `add_service_fields` → `normalise_logger_name`
  (`app.<module>` becomes `ticketlab.<module>`) → `filter_allowed_keys` → hand-off to
  `structlog.stdlib.ProcessorFormatter`. In the formatter, for structlog and third-party records
  alike: `format_exception` (stack trace into `exc_info` at ERROR and above only; `exc_type` always)
  → `redact` → `sanitize` → `JSONRenderer` (`json`; forced in `aws`) or `KeyValueRenderer`
  (`console`, the local default). `format_exception` runs before `redact`, so exception messages and
  stack traces are redacted like any other value (S-26). Values that are not strings or plain
  numbers (dicts, lists, exception objects) are turned into text before `redact`, so nothing
  reaches `sanitize` unredacted. Only structlog's own `_record` and `_from_structlog` keys are
  exempt from the allow-list; any other key, `_`-prefixed or not, must be declared. structlog's `ConsoleRenderer` is not used:
  it prints the exception again from `sys.exc_info()` on extra lines, outside `redact` and `sanitize`.
- `ProcessorFormatter` routes third-party loggers through the formatter stage (`foreign_pre_chain`
  adds level, logger, timestamp and service fields), so uvicorn, Celery, SQLAlchemy and botocore
  lines are redacted, escaped and rendered like ours. Their message text becomes `event` (it is
  free text, not a catalogue name), so the levels below keep chatty third-party lines out. One
  handler on the root logger writes to standard output; `uvicorn`, `uvicorn.error` and the
  `celery` loggers propagate to it. `logging.raiseExceptions` is `False`, so a failing handler
  never makes the standard library print the raw, unredacted record to standard error.
- Third-party levels: `uvicorn.access` disabled and uvicorn started with `--no-access-log`
  (replaced by `ticketlab.access`); `sqlalchemy.engine` WARNING (INFO prints SQL with parameters;
  `echo=True` is forbidden); `botocore`, `boto3`, `urllib3`, `httpx`, `httpcore`, `kombu` WARNING
  (their DEBUG and INFO lines can contain signed URLs or headers); `celery` INFO, except
  `celery.app.trace` WARNING (its INFO line prints the task's return value; TicketLab logs
  `task.succeeded` itself). A filter on `celery.app.trace` drops Celery's own ERROR record of a
  failed task (recognised by its `data`), because `task.failed` already reports it; every other
  record of that logger is kept. A filter on `celery.worker.request` drops "Task handler raised error" only when
  its exception is `WorkerLostError`: `task.failed` already reports that loss or, when its retry could not be sent,
  Celery's own "Failed to retry task" (ERROR). The same message with another exception is kept.
- `multiprocessing` (billiard, Celery's process pool) is at WARNING and has our handler itself: billiard turns its
  propagation off, and without a handler Python prints its records to stderr, unformatted and unredacted. Its
  "Process ... exited with ..." is lowered to WARNING, because the ERROR is the one of the task; it stays because it has
  the signal and is the only line when a process dies without a task. Its other errors keep their level.
- `filter_allowed_keys` keeps only keys from the schema above and the per-event fields declared in
  `app/infrastructure/logging/events.py` (`adapter_family`; `fields`, `types`; `count`; `attempts`;
  `ticket_type_id`, `delta`; `replayed`; `provider_ref`; as listed in the catalogue rows). An unknown key is dropped; with
  `settings.log_strict=True` it raises in the caller, naming the key but never its value.
  `log_strict` defaults to `False` everywhere, only the test fixtures turn it on
  (`tests/factories.py`), and `AwsInfrastructure` refuses it at startup.
- `redact` replaces, in every string value including exception messages and stack traces: JWTs
  (`eyJ...`), `Bearer ` values, emails, `X-Amz-Signature`/`X-Amz-Credential`/`X-Amz-Security-Token`
  query parameters, `sha256=<hex>` signatures, passwords inside connection URLs
  (`scheme://user:password@host`), the exact values of the process's own secrets (the database,
  Redis and RabbitMQ passwords, `identity_pepper`, `jwt_dev_secret` and the `X-Origin-Verify` values,
  each also in its percent-encoded and `repr()` forms), presigned-POST form fields
  (`x-amz-signature`, `x-amz-credential`) and,
  from iteration 2, DNI-shaped numbers (7 or 8 digits, with
  or without dots, as a whole token) with `[REDACTED:<kind>]` (S-26). The DNI pattern may also
  catch other 7–8 digit numbers inside strings; that over-redaction is accepted, because amounts
  and counts are logged as numbers, not strings. `log_vectors.json` gains DNI vectors.
- Audit goes through the `AuditTrail` port (`app/ports/audit.py`) with one method,
  `record(event: AuditEvent) -> None`. `AuditEvent` and its enums live in `app/domain/audit.py`:
  `AuditAction` is the event name (`event` key), `Operation` is what was attempted (`action` key),
  plus `ActorType`, `ResourceType` and `Outcome`. An actor that is neither given nor bound to the
  request context is `anonymous`. `StructlogAuditTrail` writes to `ticketlab.audit`;
  `InMemoryAuditTrail` in `tests/fakes/` lets tests assert audit events. Services receive the port
  by injection, like any other port.
- Diagnostic logging: modules use `log = structlog.get_logger(__name__)` at module level. This is
  the one allowed module-level object: a stateless proxy, not a dependency. `app/domain/` never logs;
  it raises.
- Log once, where the outcome is decided: either handle and log, or raise. Never log and re-raise.
  The one exception is `commit.outcome_unknown`: the service records it and the error goes on. It is
  the audit event of the change, not a second line about the error.
  `log.exception` appears only in the last-resort handlers: the API (`RequestContextMiddleware`,
  which answers the 500 with `request_id` only), Celery `worker_process_init` (the process then
  exits with 78), Celery `task_failure` (`task.failed`, `app/worker/task_logging.py`) and the Lambda wrapper.
  A handled `TicketLabError` is logged once by `log_handled_error`, from its class attributes
  (`log_event`, `log_level`, `code`, `log_context`) and without a stack trace, except the classes
  that mean a bug (`log_stack`). In the API, an error whose `log_event` is an `AuditAction` is
  recorded through `AuditTrail` instead, never both. A dependency failure that a service absorbs
  goes through the `FailureLog` port, which calls the same `log_handled_error` (`15-errors.md`).
- A transaction that writes is opened with `audited_change` (`app/services/changes.py`), and the
  service declares its events inside it, with one call to `change.stores(first, *others)`: at least one success and,
  before it, the failure that explains it, if any (`payment.mismatch`, then `payment.refunded`). After the
  COMMIT the helper records them in that order. After an unknown COMMIT it records the failures as they are, because
  they were found anyway, and one `commit.outcome_unknown` in place of the successes. It awaits nothing, so a
  cancelled request leaves the lines too.
- Logging must never break a request: a failing processor falls back to a minimal line
  (`timestamp`, `level`, `event`, `request_id`) and never raises into application code. Only
  `log_strict=True` (tests) lets the failure surface.
- Settings (`pydantic-settings`): `log_level` (default `INFO`), `log_format` (`console` or `json`,
  default `console`), `log_strict` (default `False`), `service_name` (default `api`; compose sets it
  per container through `TICKETLAB_SERVICE_NAME`), `app_version` (default `dev`; the backend
  Dockerfile sets `TICKETLAB_APP_VERSION` from the `GIT_SHA` build argument, which `make up` passes as
  `git rev-parse --short HEAD`). With `runtime=aws`, `configure_logging` refuses `log_level=DEBUG`,
  a `log_format` other than `json` and `log_strict=True` before it configures anything, so every
  entry point (API, worker, Beat) fails at startup with `config.invalid` and exit status 78;
  `AwsInfrastructure` repeats the check. The `config.invalid` line is always written directly as
  JSON (redacted and escaped), because at that point logging is either not configured yet or
  configured in a way that was just refused. Any other exception while configuring logging or
  building the app also exits 78, with `reason` `logging_setup_failed` or `startup_failed`. In a
  worker child, the exit after a failed start happens even if the log call itself fails.

### Lambdas

- No logging dependency: the SAM template sets `LoggingConfig: {LogFormat: JSON, ApplicationLogLevel: INFO, SystemLogLevel: WARN}`
  on every function, and handlers use the standard `logging` module with `extra={...}`; Lambda emits
  `timestamp`, `level`, `message`, `logger`, `requestId` and the `extra` keys as one JSON object.
  Do not call `setLevel` in code: it overrides `ApplicationLogLevel`.
- Each function keeps a small `_logging.py` with the same allow-list, `redact` and `sanitize` rules
  as the backend (Lambdas never import `backend/`); a shared set of test vectors in
  `lambdas/tests_shared/log_vectors.json` keeps both implementations identical.
- Each handler is wrapped by a last-resort decorator that logs `error.unhandled` with the stack and
  returns a generic response (`15-errors.md`).
- Identity in Lambda logs: `checkin` logs `actor_id` from the `door_access` item's `staff_id`, and
  only `subject_hash` when no item exists; `pre_signup` and `post_confirmation` log only `identity_hash`; `pre_token` logs no
  identifier at all (its role cannot read `identity_pepper`), only `trigger_source` and the outcome.

## Destinations, retention and protection (ASVS 16.4.2, 16.4.3; ISO 8.15; PCI DSS 10.3)

- Local (decision of 2026-10-23): logs live only inside the Docker Desktop virtual machine. Containers
  write to stdout and `infra/compose.local.yml` sets the `json-file` driver with `max-size: 10m` and
  `max-file: 3` on every service (at most about 30 MB per container). Read them with
  `docker compose -f infra/compose.local.yml logs [-f] [service]`. They are deleted when a container
  is removed or recreated (`docker compose down`, `up --build`); that is intended, since local logs are
  for development only. No log files, log folders or volumes for logs on the Mac, and no Makefile
  target that exports them.
- AWS, EC2: `infra/compose.aws.yml` uses Docker's `awslogs` driver per service with
  `awslogs-region=us-east-1`, `awslogs-group` from the inventory, `mode=non-blocking` and
  `max-buffer-size=4m`, so a CloudWatch slowdown never blocks the API (lines may be dropped instead;
  accepted risk in `11-security.md`). Log groups are created beforehand by `/aws-provision` with
  their retention set, so the instance role never needs `logs:CreateLogGroup`.
- AWS, IAM: `ticketlab-ec2` may only `logs:CreateLogStream` and `logs:PutLogEvents` on
  `/ticketlab/ec2/*`. No role used by the application can read, change retention or delete logs, so a
  compromised instance cannot erase its trail (PCI DSS 10.3.2). The developer reads logs through the
  `ticketlab-dev` IAM user.
- Retention: 14 days on every CloudWatch log group (`08-aws.md`), set explicitly; "Never expire" is
  not allowed. Lambda log groups are declared in the SAM template with that retention, because a log
  group that Lambda creates on its own never expires. CloudWatch's free allowance (5 GB per month)
  is shared by ingestion, stored logs and Logs Insights scans, so longer retention eats into it;
  scope every Logs Insights query to a short time range.
- Account audit: CloudTrail event history (90 days, free, read-only, no trail and no S3 bucket,
  decision of 2026-10-23). It cannot be modified or deleted by any role of the application.
- The production reference is at least 12 months with 3 months searchable (PCI DSS 10.5.1). It
  cannot be met on the Free plan, which lasts at most six months before the account closes; the
  shorter periods are accepted risks in `11-security.md`.
- Encryption at rest: CloudWatch Logs default encryption; no customer-managed KMS key (cost).
- Time (ASVS 16.2.2, ISO 8.17, PCI DSS 10.6): all timestamps are generated in UTC by the
  application; EC2 uses the Amazon Time Sync Service configured by default on Amazon Linux 2023
  (verify with `chronyc sources` on Day 9); Lambda and managed services keep their own clocks.

## Alerting (OWASP Top 10:2025 A09; ISO 8.16)

CloudWatch metric filters on the JSON fields feed alarms, and every alarm notifies the SNS topic
`ticketlab-alerts` (email). Each alarm is reviewed by `aws-cost-guard-agent` and created through
`/aws-provision`.

| Alarm | Source | Threshold |
| --- | --- | --- |
| `ticketlab-sqs-dlq` | Metric math: sum of SQS `ApproximateNumberOfMessagesVisible` on `ticketlab-notifications-dlq` and `ticketlab-indexer-dlq` (two alarm metrics) | > 0 |
| `ticketlab-api-5xx` | API Gateway `5xx` metric | > 0 in 5 minutes |
| `ticketlab-critical-events` | Custom metric `TicketLab/CriticalEvents`, fed by the filter `{ $.level = "critical" }` on each `/ticketlab/ec2/*` and `/aws/lambda/*` group (several filters, one metric) | ≥ 1 in 5 minutes |
| `ticketlab-task-dead-lettered` | Custom metric `TicketLab/TaskFailed`, filter `{ $.event = "task.failed" }` on `/ticketlab/ec2/worker` | ≥ 1 in 5 minutes |
| `ticketlab-security-burst` | Custom metric `TicketLab/SecurityEvents`, filter `{ $.security_event = "authz_fail" \|\| $.security_event = "excess_rate_limit_exceeded" \|\| $.event = "origin.rejected" \|\| $.event = "webhook.signature_invalid" }` on `/ticketlab/ec2/api` and `/aws/lambda/checkin` | ≥ 20 in 5 minutes |
| `ticketlab-lambda-errors` | Lambda `Errors` metric for the whole account (no `FunctionName` dimension): one alarm for every function | ≥ 1 in 5 minutes |

No filter reads `outcome`, and `commit.outcome_unknown` matches none of them: it is WARNING, has no
`security_event` and its name is not listed. `ticketlab-api-5xx` still counts the 503 the client got.
A future filter on `outcome` must match exact values, never `!= "success"`, so that `unknown` is not
counted as a failure.

Free plan budget (checked 2026-10-23 on the CloudWatch and SNS pricing pages): 6 standard alarms (7
alarm metrics, because the DLQ alarm reads two queues) and 3 custom metrics, inside CloudWatch's free
10 alarm metrics and 10 custom metrics per month; SNS
email delivery is inside its free 1,000 emails per month. A new alarm or metric must keep both
counts at 10 or fewer, or be approved by the user after `aws-cost-guard-agent` reviews it.

SNS topic `ticketlab-alerts`:

- One email subscription (the owner's address, confirmed from the email AWS sends); no SMS, HTTP or
  mobile push subscriptions.
- Topic policy: only `cloudwatch.amazonaws.com` may `sns:Publish`, with condition
  `aws:SourceAccount = <account id>`; deny any request without TLS (`aws:SecureTransport = false`).
- No server-side encryption: CloudWatch alarms cannot publish to a topic encrypted with the
  AWS-managed SNS key, and a customer-managed KMS key has a monthly cost. Notifications carry only
  the alarm name, state and metric, never log content (accepted risk in `11-security.md`).
- Alarm actions on `ALARM` and `OK`, so the owner also learns when the problem clears.

Locally there is no alerting; `docker compose logs -f api worker-payments | grep -E '"level": "(warning|error|critical)"'`
is the manual equivalent.

## Tests

Logging is tested like any other behaviour. Tests live in `backend/tests/logging/`, carry
`@pytest.mark.logging` (registered in `pyproject.toml`) and are protected like `tests/security/`.

| File | Asserts |
| --- | --- |
| `test_redaction.py` | Every vector in `log_vectors.json` (JWT, `Bearer`, email, presigned URL and presigned-POST fields, signature, connection-URL password with and without a user, origin secret) is absent from rendered output, including inside an exception message, a chained driver error and a third-party record; one exception carrying a JWT, an email and a presigned URL leaks none of them; `Authorization`, `X-Signature`, `X-Origin-Verify`, the query string and the request body never reach a line; dicts, lists and exception objects are redacted; a percent-encoded password is redacted; `_`-prefixed keys are not exempt from the allow-list |
| `test_allowed_keys.py` | An unknown key raises with `log_strict=True` and is dropped with `log_strict=False` |
| `test_event_names.py` | AST scan of `app/`: the first argument of every logger call is a `LogEvent` or `AuditAction` member; no f-strings or `%` formatting in logger calls |
| `test_access_log.py` | One `http.request.completed` per request with the route template (`<unmatched>` for unknown paths), no query string, `X-Request-ID` generated and never taken from the client, `edge_request_id` only when well formed, health checks excluded by route (`/api/v1/health-x/...` is still logged), full template through nested routers, no context leak between requests |
| `test_sql_parameters.py` | A database error logged with its stack trace never shows the bound values (`hide_parameters=True` on both engines) nor PostgreSQL's `DETAIL` text, which quotes the row (`Redact`) |
| `test_ip_hash.py` | `ip_hash` from the socket peer locally (never `X-Forwarded-For`) and from `CloudFront-Viewer-Address` in `aws` (IPv4, IPv6 with and without brackets as its /64, IPv4-mapped); no `ip_hash` when the origin check failed |
| `test_log_injection.py` | A `User-Agent` with CR, LF, NUL, NEL and ANSI escapes produces one line with the characters escaped, for both renderers; `U+2028`/`U+2029` are escaped; long values and stack traces are capped |
| `tests/integration/test_expiry_worker.py` | A reservation request's `request_id` appears as `correlation_id` in the `expire_reservation` task log, on every tick, and in the outbox row (it needs the real worker, so it lives with the integration tests and carries the `logging` marker) |
| `tests/integration/test_payment_worker.py`, `tests/integration/test_payment_recovery_worker.py` | Real workers: `process_payment` keeps the `correlation_id` of its message in its audit lines and its outbox row; a payment recovered by the sweep carries the sweep's; a bug leaves one `task.failed` and no audit line |
| `tests/integration/test_payment_decision.py` | No outcome of storing a decision, a database error included, logs the card or the payload (S-26) |
| `test_task_logging.py` | Task context bound before and cleared after each task; a missing or foreign correlation id is replaced; `task.retry_scheduled` and `task.failed` with their fields; only Celery's duplicates of a task failure and of a lost process are dropped; a lost process whose retry cannot be sent leaves one ERROR; a pool process that exits is a WARNING in the log format. `tests/integration/test_dead_letter.py` checks the same on a real worker: one retry, exactly one ERROR line, one `correlation_id`; `tests/integration/test_lost_process.py` does it for a process that is killed |
| `test_levels.py` | A 404 logs no WARNING or ERROR; a forced exception logs exactly one `error.unhandled` at ERROR and answers the 500 with `request_id` only; a handled `DependencyUnavailable` logs once without a stack trace; a failing processor falls back to the minimal line |
| `test_unknown_outcome.py` | The `commit.outcome_unknown` line is WARNING, has no `security_event` and matches no metric filter of this file |
| `tests/unit/test_audited_change.py`, `tests/unit/test_audited_transactions.py` | Which end of a transaction leaves which events; the unknown event keeps only the listed fields; only the listed use cases open a transaction without `audited_change`, and a success is declared only inside `stores(...)` |
| `tests/integration/test_unknown_commit.py` | Every audited operation with a COMMIT stored, not stored and cancelled leaves one `commit.outcome_unknown`; none when nothing would change; the API answers the same 503 with one audit line and one error line. `test_expiry_worker.py` links an unknown expiry to its `task.noop` retry by `correlation_id` |
| `test_startup.py` | Invalid settings log one `config.invalid` line (names and types, no values) and exit 78; `AwsInfrastructure` refuses `DEBUG`, `console` and `log_strict` |
| `test_fail_closed.py` | `configure_logging` and the Celery main process refuse unsafe aws logging; an aws API in console format still writes `config.invalid` as JSON; a crash while configuring logging exits 78; a worker child exits even if its error log call raises; `log_context` cannot override `outcome` or `error_code`; `celery.app.trace` is at WARNING and `logging.raiseExceptions` is off |
| Flow tests | Each flow in `04-flows.md` asserts its audit events through `InMemoryAuditTrail` (for example, the Tampered webhook scenario asserts `payment.mismatch` and `webhook.signature_invalid`) |

Static checks in `ruff`: `G` (flake8-logging-format), `LOG` (flake8-logging), `T20` (no `print`),
`BLE` (no blind `except`), `S110` and `S112` (no `try`/`except`/`pass`), `TRY400` and `TRY401`.
