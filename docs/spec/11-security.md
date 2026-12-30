# 11 · Security

Threat model: STRIDE per flow and trust boundary (Shostack, *Threat Modeling*, 2014), mapped to the
OWASP API Security Top 10 2023 and checked against OWASP ASVS 5.0. Design principles: least
privilege, complete mediation, fail-safe defaults (Saltzer & Schroeder, 1975). Tokens follow
RFC 8725 (JWT BCP) and RFC 9700 (OAuth 2.0 Security BCP).

## Trust boundaries

| Boundary | Crossing | Controls |
| --- | --- | --- |
| TB1 | Internet → CloudFront | HTTPS only, HSTS, CSP and security headers, API Gateway throttling behind it |
| TB2 | Edge → compute | CloudFront → API Gateway over HTTPS with `X-Origin-Verify`; API Gateway → EC2 through a private VPC link; one IAM role per Lambda |
| TB3 | EC2 → RDS | TLS `verify-full`, `ticketlab_app` role with DML only, `statement_timeout` |

EC2 accepts inbound traffic only from the VPC link security group. RDS accepts 5432 only from the
EC2 security group.

## Controls (IDs referenced in code reviews and tests)

| ID | Threat | OWASP | Required control |
| --- | --- | --- | --- |
| S-01 | Cleartext CloudFront → origin hop; any CloudFront distribution can reach a prefix-list-only origin | API8 | CloudFront → API Gateway → VPC link → EC2. FastAPI middleware and the `checkin` Lambda reject requests without a valid `X-Origin-Verify` (constant-time compare, two values accepted during rotation); only `/api/v1/health*` from a loopback socket peer is exempt, for the container healthcheck, and for any other peer those routes answer 404. The peer is never taken from a forwarded header (`uvicorn --no-proxy-headers`) |
| S-02 | Door staff of one organiser validates tickets of another event | API1, API5 | Per-event door assignment (CU-15). `checkin` requires the item `door_access(event_id, staff_subject = token sub)` |
| S-03 | Forged, replayed or underpaid webhook | API10 | HMAC over `timestamp + "." + raw_body`, 300 s tolerance, payment must exist and be `PENDING`, amount and currency must equal the payment's (copied from the reservation); an approved payment that fails any check is refunded, never applied; only the first decision of a payment is stored, and a different one later is audited (`payment.decision_conflict`), not applied or refunded |
| S-04 | ReportLab markup injection (file read, CVE-2023-33733) | API7 | `xml.sax.saxutils.escape` on every user-supplied string before `Paragraph`, `reportlab>=4`, no `<img>` from data, IMDSv2 required |
| S-05 | Ticket hoarding (OWASP API6 names ticket purchases) | API6 | One active `HELD` reservation per buyer and event (partial unique index), limit of 6 per identity checked in PostgreSQL under an advisory lock, per-user and per-IP rate limits (`06-api.md`), verified email, API Gateway throttling, audit of rejected attempts |
| S-06 | Self-assigned privileged roles | API5 | Any authenticated user is a buyer; `organizer` granted only by an admin script; sign-up never selects groups; Cognito "Prevent user existence errors" on |
| S-07 | Malicious or oversized poster upload | API4 | Presigned POST with `content-length-range` (1 B–5 MB) and fixed `Content-Type`; server-generated key; magic-byte check on confirm (JPEG/PNG only), delete on failure; `nosniff` |
| S-08 | Token theft through XSS | API2 | Tokens in memory only; strict CSP; no `dangerouslySetInnerHTML`; 15-minute access tokens; logout revokes the refresh token (`/oauth2/revoke`) and ends the Managed Login session (`/logout`) |
| S-09 | Mass assignment / excessive data exposure | API3 | Per-operation Pydantic models with `extra="forbid"`; explicit `response_model`; `jti`, `raw_payload`, `organizer_id` of others never returned |
| S-10 | Expensive search queries, deep paging | API4 | `simple_query_string`, `q` ≤ 100 chars, `page` ≤ 50, `page_size` ≤ 50; cache only public data with normalised keys |
| S-11 | Over-privileged database user | API8 | `ticketlab_migrator` (DDL, used only by Alembic), `ticketlab_app` (SELECT/INSERT/UPDATE on app tables, no DDL, DELETE only on `event_staff` and `ticket_types`), `statement_timeout=5s`, `idle_in_transaction_session_timeout=30s`, RDS parameter `log_statement=ddl` |
| S-12 | Default broker and cache credentials, exposed ports | API8 | RabbitMQ: delete `guest`, user `ticketlab` on vhost `ticketlab`; Redis: `requirepass` / ACL user; in `compose.aws.yml` only `api` publishes a port (8000, reachable only from the VPC link security group), RabbitMQ and Redis publish none; management UI via SSM port forwarding |
| S-13 | Out-of-order or duplicated events | — | OpenSearch `version_type=external` with `events.version`; conditional `PutItem` in notifications; Lambdas validate `source="ticketlab.core"` and the detail schema |
| S-14 | JWT confusion between session and ticket tokens | API2 | Session: `algorithms=["RS256"]`, `iss`, `client_id`, `token_use=access`. Ticket: `algorithms=["EdDSA"]`, `typ="tl-ticket+jwt"`, `iss="ticketlab"`, `aud="ticketlab-door"`, `kid` |
| S-15 | Exposed docs and dev endpoints | API9 | `docs_url=None`, `openapi_url=None` in `aws`; dev routes not registered by `AwsInfrastructure`; `TrustedHostMiddleware` |
| S-16 | No trail of sensitive actions; no alerting | — | `AuditTrail` port writing the fixed audit schema (`actor_type`, `actor_id`, `action`, `resource_type`, `resource_id`, `outcome`, `reason`, `request_id`/`correlation_id`, `ip_hash`) for the success and the failure of every sensitive action, and `outcome=unknown` when nobody knows whether its change was stored; no personal data or tokens; container logs shipped to CloudWatch with write-only permissions; metric filters and alarms on critical events, dead-lettered tasks and security bursts, emailed through SNS; CloudTrail event history for account activity (`14-logging.md`) |
| S-17 | CSV formula injection (CU-12, iteration 2) | — | Prefix `'` to cells starting with `=`, `+`, `-`, `@`, tab or carriage return |
| S-18 | Image decompression bomb (CU-14, iteration 2) | API4 | `PIL.Image.MAX_IMAGE_PIXELS`, Lambda memory and timeout limits, JPEG/PNG only |
| S-19 | Costly GraphQL queries (CU-13, iteration 2) | API4 | Depth ≤ 4, query cost limit, alias limit, introspection off in `aws`, public fields only |
| S-20 | Voided tickets still accepted (CU-16, iteration 2) | — | Write a `REVOKED` item to `checkins` before marking tickets `VOID` |
| S-21 | Scripts win the on-sale race (OAT-005) | API6 | Iteration 2: virtual waiting room, on by default for events with `on_sale_at`; joining requires a DNI verified before a published per-event cutoff (S-29); places drawn by lottery at `on_sale_at` among those who joined before it (S-30); single-use admission tokens |
| S-22 | One person with many accounts (Sybil, OAT-019) | API6 | Canonical email checked at pre sign-up and recorded only after the email is verified (`post_confirmation`), so nobody can squat someone else's identity with an unverified sign-up; disposable domains rejected; `users` unique per (`auth_issuer`, `identity_hash`) as the final barrier (403 `identity_conflict`); limits per identity and per payment method; iteration 2 binds one verified DNI to each account (S-29) |
| S-23 | Holding stock without buying (OAT-021) | API6 | Two abandoned reservations (expired or cancelled) in an event block reserving there for 30 minutes |
| S-24 | Automation from datacenters or repeated fingerprints | API6 | Iteration 2: `RiskPolicy` with CloudFront ASN and JA4 signals; graduated response; no permanent automatic blocks |
| S-25 | No proof of a human | API6 | Iteration 2: Turnstile step-up, validated server-side, single use |
| S-26 | Secrets or personal data in logs; log injection (CWE-532, CWE-117) | API8 | Allow-listed log keys; redaction of tokens, emails, signatures and presigned URLs; keyed hashes for IP, JA4, payment fingerprint and idempotency keys; control characters escaped; constant event names; route templates instead of raw paths (`14-logging.md`) |
| S-28 | Broken identity binding: users keyed by the identity provider's id, accounts linked by email, or an email change that escapes purchase limits (OpenID Connect Core §2: `sub` is unique and never reassigned only within its issuer) | API2 | `users.id` is a UUIDv7 of our own; (`auth_issuer`, `auth_subject`) unique, stored as opaque text, never a key or a foreign key, never logged in clear (`subject_hash`); accounts are never linked by email (403 `identity_conflict`); `email` and `identity_hash` fixed at provisioning; app client scopes `openid email` only, so users cannot change their email through the Cognito API; a token without a verified `email` claim is rejected; tests: Cognito-style and non-UUID `sub`, same email with a new `sub`, email mismatch, concurrent first requests (ADR 0010) |
| S-27 | Internal details in error responses; failing open (CWE-209, CWE-636; OWASP Top 10:2025 A10) | API8 | Typed exceptions with stable codes, fixed English titles and templated details; 5xx bodies with `request_id` only; exceptions inside security checks reject the request (503 when Redis is down during rate limiting); one last-resort handler per process (`15-errors.md`) |
| S-29 | Many accounts or freshly bought aged accounts in a high-demand queue (Sybil, OAT-019) | API6 | Iteration 2 (CU-18): one verified DNI per account (`users.dni_hash` unique, HMAC with `dni_pepper`, never the DNI in clear), immutable once approved; verified before a cutoff the event publishes (`on_sale_at - identity_lead_hours`), measured from verification, never from account age; one generic rejection whether or not the DNI is already bound; result only through the signed identity webhook (timestamp + HMAC, separate secret) |
| S-30 | An unfair or manipulable draw: re-rolls, early positions, predictable order, lost places | API6 | Iteration 2 (CU-17): one draw per event (exclusive advisory lock + `queue_drawn_at` re-check), covering exactly the entries with `joined_at < on_sale_at` (database clock, shared/exclusive advisory lock, READ COMMITTED); no position before the draw; shuffle with `secrets.SystemRandom`; positions persisted in `queue_entries` with Redis as a rebuildable cache (ADR 0013) |

Details for S-21..S-25, S-29 and S-30: `12-bot-defense.md`. Details for S-16, S-26 and S-27: `14-logging.md` and `15-errors.md`. Details for S-28: F0 in `04-flows.md` and `06-api.md`.

## Baseline rules for all code

- Authorisation on every object access (ownership or assignment), answered with 404 when the caller may not see the resource.
- Validate input with Pydantic at the boundary; bound every string, list and number.
- Never build SQL, OpenSearch queries, file paths or S3 keys from raw user input.
- Never log tokens, QR payloads, presigned URLs, passwords, full emails or request bodies. Hash emails when they must be correlated. Full rules and the log inventory: `14-logging.md`.
- Generic error bodies to clients (problem details with a specific `code` and `request_id`); details only in server logs. Catalogue and fail-closed rules: `15-errors.md`.
- Same-origin only: no `CORSMiddleware`. Bearer tokens in headers, no cookies, so CSRF does not apply; revisit if a BFF with cookies is adopted.
- Client IP for rate limiting comes from the `CloudFront-Viewer-Address` header, trusted only because the origin is private and `X-Origin-Verify` proves the request crossed CloudFront; never from the first `X-Forwarded-For` value. Missing in `aws` means reject (fail closed).
- Least privilege for secrets: Lambdas read only `ticketlab/edge`; the QR private key, database passwords, webhook secrets and, from iteration 2, `dni_pepper` live in `ticketlab/app`, which only EC2 reads (`08-aws.md`).
- Lock order and advisory locks follow `05-async.md`; limits are never enforced by a Redis counter alone.
- Dependencies pinned by `uv.lock` and `package-lock.json`; `pip-audit`, `npm audit` and gitleaks run in CI. Runtime and dependency risks (R-01..R-06), the weekly watch and how vulnerability fixes are proposed are in `13-runtime.md`.

## Frontend headers (CloudFront response headers policy)

```
Content-Security-Policy: default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:;
  connect-src 'self' https://<cognito-domain> https://<media-bucket>.s3.us-east-1.amazonaws.com; frame-ancestors 'none'; object-src 'none'; base-uri 'none';
  form-action 'self' https://<cognito-domain>
Strict-Transport-Security: max-age=31536000; includeSubDomains
X-Content-Type-Options: nosniff
Referrer-Policy: no-referrer
Permissions-Policy: camera=(self), microphone=(), geolocation=()
```

From iteration 2 (Turnstile), add `https://challenges.cloudflare.com` to `script-src` and a
`frame-src https://challenges.cloudflare.com` directive.

## Accepted risks

| Risk | Why accepted |
| --- | --- |
| The fake gateway lets a buyer approve their own payment | It is the simulated provider; route exists only with `fake_gateway_enabled`; the webhook never trusts the buyer |
| The fake identity provider lets a user approve their own DNI verification (iteration 2) | It is the simulated provider, like the fake gateway; the route exists only with `fake_kyc_enabled`; state changes only through the signed webhook, never the browser; a real provider replaces the adapter behind `IdentityVerifier` |
| Malformed JSON is refused before the IP bucket (S-05) | FastAPI parses the body before any dependency; the cost is parsing at most 64 KB, and API Gateway throttles (`06-api.md`, 2026-12-27) |
| IPv6 is limited and logged per /64 (S-05, S-26) | Addresses of one /64 look the same in the logs, and a client holding a /56 or /48 still gets 256 or 65,536 IP buckets; the identity bucket is the limit that holds on authenticated routes (2026-12-27) |
| API Gateway default URL reachable without CloudFront | Blocked by `X-Origin-Verify`; removing it needs a custom domain |
| No AWS WAF | ~USD 6–8/month of credits; throttling and Redis limits cover the academic scope; Shield Standard is included |
| Single EC2, Single-AZ RDS | Cost |
| MFA optional | Recommended for organisers, not enforced |
| Human farms with real identities and cards | Sybil resistance only raises cost; tickets bound to the holder's account are the business control |
| No automated identity check at the door | The QR carries no personal data (S-14) and the `checkin` Lambda never reads PostgreSQL, so the scanner cannot show the holder. The PDF prints the holder's email and, from iteration 2 when verified, the masked DNI (`**.***.123`); a venue may compare them with an ID by hand. An automated check would need personal data in DynamoDB and is out of scope |
| A `PENDING` payment whose webhook never arrives stays `PENDING` | Simulated provider; it blocks nothing and a late approval is refunded |
| Turnstile is a third party | Free and limited to human verification; no personal data sent besides the client IP |
| Log retention of 14 days in CloudWatch | Academic scope and the shared 5 GB free allowance; the production reference (12 months, 3 searchable, PCI DSS 10.5.1) is impossible on a Free plan account, which lasts at most six months |
| No CloudTrail trail: account audit relies on the 90-day event history | Free and tamper-proof, but management events only, no log file integrity validation and no copy outside the account; the owner chose on 2026-10-23 not to create a trail or a log bucket |
| `awslogs` in non-blocking mode can drop lines during a long CloudWatch outage | Keeps the API responsive (ASVS 16.5.2); the buffer is 4 MB per container |
| Temporary, until Day 5 in `09-roadmap.md`: `CompleteDoorAssignments` writes without an audit event | `GET /me` can fill `event_staff.staff_id` for the caller's pending door assignments and record nothing, whatever the outcome of the COMMIT. The `event_staff` row is the only record (2026-12-29) |
| A crash between COMMIT and the audit log line loses the audit event | The line is written after the commit, so a process that dies in between leaves a stored change without one, and a redelivered expiry finds it done and ends as `task.noop`. `outcome=unknown` does not cover it: nobody is left to write it. The changed rows, and the outbox row when there is one, are the record. For payments, `decided_at`, `updated_at` and `refund_reason` say when and why, so they need no audit record in the same transaction (ADR 0019, 2026-12-30) |
| A task that takes its whole container down every time is redelivered without limit | RabbitMQ requeues the message and nobody counts it: Celery only counts a lost process while its main process lives. Every worker container has a memory limit, so the kernel kills the child and not the container (ADR 0020, 2026-12-30) |
| Temporary, until Day 4C in `09-roadmap.md`: a task that raises `MemoryError` stops its whole worker and is redelivered without limit | Measured with a real worker (2026-12-30): the message never reaches `dead_letter` and stops the worker again after each restart, so everything else on its queues waits. Memory limits do not prevent it. No task of 4A handles large data; the fix comes before the first PDF task (ADR 0020) |
| Temporary, until the alarms are decided on Day 10: nothing notifies `payment.decision_conflict` | It can mean that the provider charged a buyer whose payment is stored as rejected: nothing is confirmed or refunded (business rule 15, ADR 0019). It is a WARNING, so only somebody reading the log finds it. The provider is simulated and no real money moves (2026-12-30) |
| Temporary, until "Before Day 6 — `Idempotency-Key` on `POST /events`" in `09-roadmap.md`: repeating a `POST /events` after a 503 can leave a duplicate draft | It has no idempotency key, and the 503 itself invites the retry with `Retry-After`. If the organiser publishes both drafts, the same event is on sale twice, each with its own capacity, and the oversell checks work per event, so they do not see it. The MVP cannot delete a draft. Local development only until then: nothing is deployed before Day 9 (2026-12-28) |
| An abandonment is not counted (S-23) when Redis fails, or the process dies, after the COMMIT of the expiry or cancellation, or when that COMMIT has an unknown outcome | The counter lives only in Redis and nothing rebuilds it. The buyer gets at most one extra hold for each lost count; the limit of 6 per identity and the single active hold still apply, because PostgreSQL enforces them (2026-12-29) |
| The local `beat` container receives the application database and Redis passwords and uses neither | `Settings` requires them in every process. The migrator password and the dev JWT key are not passed to it (`test_s12_compose_ports.py`). Local only: review it before the AWS Compose file is written (2026-12-29) |
| A Redis restart clears every abandonment penalty | Redis has no persistence, so a blocked identity can reserve again at once. The same two limits still apply (2026-12-29) |
| Redis can show fewer units than there are until `reconcile_stock` repairs it, normally in about 10 minutes | After a lost release, an unknown COMMIT, or the load of a missing key during a release. A sale is refused, nothing is oversold (ADR 0017, 2026-12-29) |
| CloudWatch Logs default encryption, no customer-managed KMS key | Cost; the application roles cannot read or delete logs |
| A revoked access token keeps working against the API until it expires | The API verifies access tokens locally against the JWKS; revocation stops refreshes, and access tokens last 15 minutes |
| SNS topic without KMS encryption | CloudWatch cannot publish to a topic encrypted with the AWS-managed key and a customer-managed key costs money; messages carry only alarm metadata |
