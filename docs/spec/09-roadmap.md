# 09 · Roadmap, tests and definition of done

Ten working days: week 1 everything runs locally; week 2 swaps adapters for AWS one by one. The
cut-off rule: on Day 10 the general use case runs end to end on AWS, even if extras are missing.
Security controls are built in the day they belong to, not at the end.

## Week 1 · Local

- **Day 1 — Skeleton.** Split into three parts, each reviewed and checked on its own; Day 1 is done when 1A, 1B and 1C are ticked.
  - [x] **Day 1A — Backend skeleton.** Repo layout, `backend/` as a uv project (`uv init --app`, `.python-version` = the 3.14 patch from `13-runtime.md`, `uv sync`) with the version floors from `13-runtime.md`, FastAPI app factory with `LocalInfrastructure` / `AwsInfrastructure`, `/health`, settings, ruff + mypy + pytest (including the ruff logging rules `G`, `LOG`, `T20`, `BLE`, `S110`, `S112`, `TRY400`, `TRY401`), `app/domain/ids.py` with `new_id()` and the first runtime guard tests (`test_interpreter.py`, `test_ids.py`).
  - [ ] **Day 1B — Local stack and async model.** `infra/compose.local.yml` with passwords on RabbitMQ and Redis, Makefile, Alembic (async `env.py` on asyncpg), `GET /api/v1/health/ready` checking DB, Redis and RabbitMQ (`06-api.md`), the async execution model for workers (per-process `asyncio.Runner`, ADR 0011) proven with a no-op task. `lambdas/` as its own uv project for tests, mounted read-only in the backend containers, with `app/adapters/local/lambda_runner.py` (`02-architecture.md`).
  - [ ] **Day 1C — Logging foundation and quality gates.** Logging foundation (`14-logging.md`): structlog configuration, `RequestContextMiddleware` with the access log, allow-list, redaction and sanitising processors, and the first `tests/logging/` tests. Pre-commit (ruff, gitleaks), GitHub Actions CI with `pip-audit`, `npm audit` and `pytest -m runtime`, the weekly `runtime-watch.yml` workflow (including the step that fails when a newer CPython 3.14.x patch than `backend/.python-version` exists) and `dependabot.yml`, and the Claude Code `SessionStart` hook that reports when the last `/runtime-watch` run is 14 or more days old (`13-runtime.md`, "Watch procedure").
- [ ] **Day 2 — Domain and auth.** Models, migrations and DB roles, domain entities with unit tests, `DevTokenVerifier` with `dev_subject()` and the `Principal` contract, caller resolution and provisioning by (`auth_issuer`, `auth_subject`) with `identity_conflict` and the S-28 tests (F0), `GET /me`, dependency chain (origin header, rate limit, auth, role, ownership), `TrustedHostMiddleware` with `trusted_hosts` (API Gateway host, `api` and `localhost`; never `*`; S-15, `06-api.md`), events and ticket types CRUD with `extra="forbid"` schemas, the exception hierarchy, error catalogue and problem-details handler (`15-errors.md`), the `AuditTrail` port with `InMemoryAuditTrail`.
- [ ] **Day 3 — Reservations.** Lua scripts, atomic `held` update in `ticket_type_id` order, GCRA buckets per IP and per identity, limit of 6 per identity in PostgreSQL under an advisory lock, abandonment penalty on expiry and cancellation (S-23), `POST /reservations` with idempotency and the one-active-reservation index, `DELETE /reservations/{id}`, Celery + RabbitMQ with three queues and DLX, `expire_reservation` and `sweep_expired_reservations`, oversell test, `correlation_id` in Celery headers, `task_acks_on_failure_or_timeout=False` with a dead-letter test.
- [ ] **Day 4 — Payments and tickets.** Idempotent checkout, fake gateway behind a flag with test cards and payment fingerprint, webhook with timestamp + HMAC and amount check (internal call with `X-Origin-Verify` and `Host: api`), per-payment-method limit under an advisory lock, `process_payment` with refunds for every approved payment that cannot be applied, `generate_ticket_pdf` with signed QR and escaped text, MinIO upload with public-endpoint presigning.
- [ ] **Day 5 — Outbox, search, door.** Outbox relay with the local publisher, `make search-init` with the explicit index mapping, versioned indexing and bounded search, caching, door staff assignment (CU-15) with `synced_at` self-healing and fail-closed revocation, `checkin` and `notifications` handlers against DynamoDB Local.
- [ ] **Day 6 — Frontend I.** Vite + strict TS, generated API types, `AuthProvider` strategy with `GET /me` loaded into the `auth` slice after sign-in, RTK Query, catalogue, detail, checkout with timer, fake gateway.
- [ ] **Day 7 — Frontend II.** My tickets, notifications, organizer dashboard with poster upload (presigned POST + confirm) and door staff, scanner. Full local demo recorded as a GIF for the README.

## Week 2 · AWS

- [ ] **Day 8 — AWS base.** Budgets, CloudTrail event history check (no trail), SNS topic `ticketlab-alerts` with the owner's email subscription confirmed, IAM user with MFA, VPC without NAT, RDS with managed secret and DB roles, `ticketlab/app` secret, S3 buckets with Block Public Access and TLS-only policy, Cognito with group `organizer`, Managed Login with app client scopes `openid email` and token revocation, the `ticketlab/edge` secret, the `pre_signup` (read-only check) and `post_confirmation` (writes `identities`) Lambdas (S-22) and the `pre_token` Lambda (event `V2_0`) that adds `email` and `email_verified` to access tokens (S-28). Adapters `AwsSecretsProvider`, `S3FileStorage`, `CognitoTokenVerifier`, `DynamoDoorAccessRegistry`, each with contract tests (the `TokenVerifier` suite includes a Cognito-style non-RFC `sub`).
- [ ] **Day 9 — Compute and entry.** EC2 with IMDSv2, instance role and swap, Compose where only `api` publishes port 8000 (RabbitMQ and Redis publish nothing), migrations against RDS as `ticketlab_migrator`, Cloud Map + VPC link + API Gateway (`$default` stage), CloudFront with `X-Origin-Verify`, the managed API policies, the SPA rewrite function and the response headers policy (check that `Authorization` and `CloudFront-Viewer-Address` reach FastAPI and record the `Host` it sees), `checkin` Lambda through SAM, DynamoDB tables, log groups with 14-day retention and the `awslogs` driver, API Gateway access logs and `X-Apigw-Request-Id` mapping. Then run the AWS verifications V-01..V-05 below and record each result before Day 10.
- [ ] **Day 10 — Events, frontend, wrap-up.** EventBridge + SQS + `notifications` Lambda, OpenSearch domain + `search_indexer`, SPA on S3 + CloudFront, end-to-end run on AWS, the 3 CloudWatch metric filters and 6 alarms from `14-logging.md` notifying `ticketlab-alerts` (send one test notification), walk through S-01..S-16, S-22, S-23 and S-26..S-28, check that sign-in, `/me`, a reservation and a door check-in work with the Cognito `sub`, final README. Stop or delete costly resources afterwards.

## AWS verifications (Day 9)

Facts this spec could not confirm without real resources. Each has a check, a pass condition and a
fallback that is already decided, so a failure is a known change, not a redesign. Run them during
`/aws-provision` (step in the last column), with read-only commands where possible; every write still
asks first. Record the date and result in the Result column and in `infra/README.md`. A fallback that
changes the design gets an ADR and the spec update in the same change; never work around a failure
by loosening a control (no `*` in trusted hosts, no distribution-wide error responses, no reserved
concurrency).

| ID | Check | Why it matters | How | Pass | If it fails | Step | Result |
| --- | --- | --- | --- | --- | --- | --- | --- |
| V-01 | CloudFront Functions are available on the account | Deep links (`/events/:id`) and the Cognito `/callback` hit S3 and get 403 without a rewrite; distribution-wide custom error responses would also replace the API's 403/404 problem details with `index.html` | Create the viewer-request function `ticketlab-spa-rewrite` (extension-less path → `/index.html`) and associate it with the default (S3) behaviour only. Open `https://<distribution>/events/<id>` and `/callback`; then `GET /api/v1/reservations/<random uuid>` with a valid token | Both pages load the SPA with 200; the API call still answers 404 `application/problem+json` | Switch the SPA to `createHashRouter` (`/#/events/:id`), set the Cognito callback and sign-out URLs to `https://<distribution>/`, drop the function, write ADR 0012 and update `07-frontend.md` and `08-aws.md` | `entry` | |
| V-02 | `Host` header that FastAPI receives behind the VPC link | `TrustedHostMiddleware` answers 400 to every request whose `Host` is not in `trusted_hosts`; the value after CloudFront → API Gateway → VPC link is not documented with certainty | Through SSM on the EC2: `sudo timeout 60 tcpdump -A -s 0 -c 20 'tcp dst port 8000' \| grep -i '^host:'` while sending `GET https://<distribution>/api/v1/health` | The captured host is the API Gateway host already in `trusted_hosts`, and `GET /api/v1/me` through CloudFront answers 200 (not 400) | Add the exact captured host to `trusted_hosts` in the `compose.aws.yml` environment (never `*`), redeploy, re-run; note the value in `06-api.md` | `entry` | |
| V-03 | `Authorization` and `CloudFront-Viewer-Address` reach FastAPI | Without `Authorization` every call is 401; without `CloudFront-Viewer-Address` every rate-limited route answers 403 `forbidden` (fail closed) | `GET /api/v1/me` and `POST /api/v1/reservations` (a real reservation of the seeded event) through CloudFront with a valid token | 200 and 201; the access log shows an `ip_hash` | `Authorization` missing: custom cache policy for the API behaviours that includes `Authorization` with minimum TTL 0 and default TTL 0. Viewer address missing: custom origin request policy = all viewer headers except `Host` plus the CloudFront viewer headers. Update `08-aws.md` | `entry` | |
| V-04 | DynamoDB always-free provisioned capacity | The four tables and the GSI are budgeted at 15 RCU / 15 WCU against a 25/25 allowance (`03-domain.md`) | Before creating the tables, open the DynamoDB pricing page (Free Tier section) and note the allowance and the date | The allowance is at least 15 RCU and 15 WCU | Lower `checkins` and `notifications` to 3/3 and the GSI to 1/1, or ask the user; never switch to on-demand without `aws-cost-guard-agent` | `entry` (DynamoDB tables) | |
| V-05 | Lambda account concurrency quota | No function reserves concurrency (`08-aws.md`); a very low account quota throttles `checkin` during the demo | `aws lambda get-account-settings` (read-only): `AccountLimit.ConcurrentExecutions` | 10 or more; note the value in `infra/README.md` | Keep the design; if the door demo is throttled, ask the user to request a quota increase in Service Quotas (free) | `lambdas` | |

## Iteration 2 (after the MVP)

All five fit the Free plan and reuse existing infrastructure; about 4.5 days.

| Order | Use case | Adds | AWS | Effort | Security |
| --- | --- | --- | --- | --- | --- |
| 1 | CU-12 Sales report | Daily Beat task writing a CSV per event to S3; presigned download for the owner | S3 (existing) | 0.5 day | S-17 formula escaping |
| 2 | CU-16 Cancel event | `EventCancelled`; revocation items in `checkins` first, then tickets `VOID`, simulated refunds, notifications | DynamoDB, EventBridge (existing) | 0.5 day | S-20 |
| 3 | CU-14 Poster thumbnail | S3 event on `posters/original/` → Lambda with Pillow (layer or container image) → `posters/thumb/` | S3, Lambda | 1 day | S-18; never write to the trigger prefix |
| 4 | CU-13 GraphQL catalogue | Strawberry at `/api/v1/graphql`, DataLoaders | none | 1 day | S-19 |
| 5 | CU-17 Waiting room and bot defense | Queue with admission tokens and account age, `RiskPolicy`, Turnstile, ASN and JA4 headers (`12-bot-defense.md`) | CloudFront headers (no charge); Turnstile external and free | 1.5 days | S-21, S-24, S-25 |

Later improvements, not scheduled: WebSocket notifications, Terraform or CDK, BFF with HttpOnly
cookies, AWS WAF.

## Scenario tests (must stay green)

| Test | Validates | How | Expected |
| --- | --- | --- | --- |
| Oversell | Lua filter + atomic `held` update + CHECK | 50 concurrent buyers, 10 tickets | Exactly 10 reservations, 40 × 409, `sold + held <= capacity` |
| Expiry | Celery countdown + RabbitMQ | Countdown shortened to 5 s in tests | Reservation `EXPIRED`, `held` back to 0, Redis stock restored |
| Duplicate and late webhook | `process_payment` idempotency | Same webhook ×3; approval after expiry; two checkouts of one reservation | One payment, one set of tickets; late case `REFUNDED`; the second checkout returns the same payment |
| Worker crash | `acks_late` redelivery | Kill the `tickets` worker mid-PDF | Task reruns; ticket `ISSUED` exactly once |
| Double check-in | DynamoDB conditional write | Two simultaneous scans of one QR | One 200, one 409 with the first scan time |
| Foreign door | `door_access` (S-02) | Staff of event A scans a valid ticket of event B | 403, no `checkins` item |
| Tampered webhook | Timestamp, HMAC, amount (S-03) | Valid signature 10 min old; valid signature with lower amount | 401; payment `REFUNDED`, reservation not confirmed, `payment.mismatch` audited |
| Forbidden fields | `extra="forbid"`, response models (S-09) | PATCH event with `status` or `organizer_id`; inspect all response schemas | 422; no response contains `jti` or `raw_payload` |
| Hostile PDF text | ReportLab escaping (S-04) | Event titled `<img src="/etc/passwd"/><font color="red">x</font>` | PDF shows the literal text, no file read |
| Cloned accounts | Identity binding (S-22) | API (CI): first request of `ana@gmail.com`, then of `a.na+2@gmail.com`; `pre_signup` with moto: a confirmed identity, then a disposable domain | API: the second gets 403 `identity_conflict`; Lambda: both sign-ups rejected; an unconfirmed sign-up never blocks a later one |
| Fair queue (iteration 2) | Admission token (S-21) | Reserve without a token, with another identity's token, and reusing a token | 403 in all three; a fresh own token gives 201 |
| Abandonment | Penalty (S-23) | Let one reservation of an event expire and cancel a second one | Third attempt answers 429 `reservation_cooldown` for 30 minutes |
| High risk (iteration 2) | Graduated response (S-24, S-25) | Datacenter ASN and reservation 0.5 s after admission | Turnstile required; without it 403 `human_verification_required` |

Test layers: domain unit tests (no IO), contract tests per port over both adapters, integration tests
with testcontainers (PostgreSQL, Redis, RabbitMQ), Lambda tests with moto, security tests in
`backend/tests/security/`, logging tests in `backend/tests/logging/`, frontend tests with Vitest + MSW, one Playwright e2e covering the general
use case.

## Definition of done

- [ ] "Attend an event" runs end to end locally (`make demo`) and on AWS.
- [ ] The eleven MVP scenario tests pass in CI.
- [ ] S-01..S-16, S-22, S-23 and S-26..S-28 implemented and, where applicable, covered by a test.
- [ ] Every flow in `04-flows.md` emits the audit events in `14-logging.md`, and every error code in `15-errors.md` is asserted by at least one test.
- [ ] No credentials in the repository; in AWS everything comes from Secrets Manager and IAM roles.
- [ ] README with architecture diagram, demo GIF, three-command local setup and a "What I learned" section per new technology.
- [ ] At least six ADRs written (see `docs/adr/0000-template.md`), including 0009 (logs and errors), 0010 (user identity) and 0011 (async services in the workers).
- [ ] Costly resources (OpenSearch, RDS, EC2) stopped or deleted after the AWS demo.
