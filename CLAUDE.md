# TicketLab

Academic portfolio project: an online box office for small events. Buyers reserve tickets
(10-minute hold), pay through a simulated gateway, receive PDF tickets with signed QR codes,
and door staff validate them from a phone browser. The goal is hands-on experience with
FastAPI, RabbitMQ and AWS. It is not a production system: no real payments, no native mobile app.

## Source of truth

`docs/spec/` is the authoritative design. Before implementing anything, read the spec file
that covers it. Do not invent endpoints, fields, queues, Redis keys or AWS resources that the
spec does not define. If the spec is wrong or silent, stop and ask; once agreed, update the
spec in the same change as the code.

| File | Read it before working on |
| --- | --- |
| `docs/spec/01-product.md` | Use cases CU-01..CU-18, authorisation model, business rules, MVP vs iteration 2 |
| `docs/spec/02-architecture.md` | Module boundaries, ports and adapters, local vs AWS mapping |
| `docs/spec/03-domain.md` | Entities, state machine, PostgreSQL and DynamoDB schemas |
| `docs/spec/04-flows.md` | Reserve, pay, issue tickets, door check-in, publish/search, door staff, poster upload |
| `docs/spec/05-async.md` | Celery tasks, RabbitMQ queues, Redis keys |
| `docs/spec/06-api.md` | REST endpoints, auth, error format |
| `docs/spec/07-frontend.md` | Screens, state management, generated API types |
| `docs/spec/08-aws.md` | AWS Free plan constraints, services, secrets, cost guardrails |
| `docs/spec/09-roadmap.md` | Day-by-day plan, iteration 2, scenario tests, definition of done |
| `docs/spec/10-design.md` | Patterns in use and rejected, SOLID rules, dependency rule |
| `docs/spec/11-security.md` | Threat model, controls S-01..S-30, baseline rules, accepted risks |
| `docs/spec/12-bot-defense.md` | Waiting room, identity limits, abandonment, risk policy, Turnstile |
| `docs/spec/13-runtime.md` | Python 3.14 risk register R-01..R-06, version floors, guard tests, dependency and vulnerability watch |
| `docs/spec/14-logging.md` | Log streams, levels, info/OK/error outcomes, line schema, event catalogue, redaction, correlation, retention, alerting |
| `docs/spec/15-errors.md` | Exception hierarchy, error code catalogue, problem details, fail-closed handling, Celery and Lambda failures |

Path-scoped rules in `.claude/rules/` load automatically for `backend/`, `frontend/`,
`lambdas/` and `infra/`; `security.md` loads for all four and `logging-and-errors.md` for `backend/`, `lambdas/` and `infra/`.

## Stack (pinned)

- Python 3.14 everywhere: backend, Celery workers and Lambda runtime `python3.14`. Its known risks (Celery support, deferred annotations, Lambda cold starts, `forkserver`) and the dependency watch are in `docs/spec/13-runtime.md`; follow it when adding or upgrading a dependency.
- `uv` manages Python, the virtual environment and dependencies. The backend venv lives in `backend/.venv` (git-ignored) and is created by `uv sync`. Never use `pip install`, `python -m venv` or a global interpreter; add dependencies with `uv add <pkg>` (or `uv add --dev <pkg>`) and run everything through `uv run`. Commit `pyproject.toml`, `uv.lock` and `.python-version`.
- Backend: FastAPI, Pydantic v2 (>= 2.14.2), structlog (JSON logs), SQLAlchemy 2 async on asyncpg everywhere (API, workers and Alembic; no psycopg), Alembic, Celery 5 (>= 5.7.0), RabbitMQ (broker), Redis (stock filter, cache, rate limiting, abandonment counters), PostgreSQL 16, boto3 (called through `asyncio.to_thread`).
- Frontend: React, TypeScript (strict), Vite, Redux Toolkit, RTK Query, react-hook-form, zod.
- Local infrastructure: Docker Compose with PostgreSQL, Redis, RabbitMQ (management image), MinIO, OpenSearch, DynamoDB Local.
- AWS (week 2): EC2, RDS, S3, CloudFront, API Gateway (HTTP API) with VPC link, Cloud Map, Lambda, DynamoDB, Cognito, SQS, EventBridge, OpenSearch Service, Secrets Manager, VPC, CloudWatch (logs and alarms), SNS (alarm emails), CloudTrail event history (no trail).
- External (iteration 2): Cloudflare Turnstile (free) for human verification only.

## Commands

Defined on Day 1 (see `09-roadmap.md`); keep them working.

- `make up` / `make down`: start or stop the local stack.
- `make test`: backend, Lambda and frontend tests. `make lint`: ruff, mypy, eslint, tsc.
- `make seed`: demo data. `make demo`: run the general use case end to end locally.
- Backend: `cd backend && uv run pytest`, `uv run ruff check . && uv run ruff format --check .`, `uv run mypy app`, `uv run alembic upgrade head`.
- Frontend: `cd frontend && npm run dev | test | lint | typecheck | gen:api`.
- Lambdas: `cd lambdas && uv run pytest <name>/tests`, `make lambdas-deps-check`, `sam build && sam local invoke CheckinFunction -e events/checkin.json`.
- Search: `make search-init` creates the local `events` index from `lambdas/search_indexer/mapping.json`.

## Non-negotiable rules

1. **Ports and adapters.** `app/domain/` and `app/services/` depend only on interfaces in `app/ports/`. They never import boto3, redis, kombu, httpx, SQLAlchemy or FastAPI. The adapter family is built by `LocalInfrastructure` or `AwsInfrastructure` according to `settings.runtime`. No module-level singletons in `backend/`; inject dependencies.
2. **Idempotent, thin tasks.** RabbitMQ delivers at least once. Every Celery task must be safe to run twice (guard on state, unique keys, or `processed_tasks`) and only runs one async service through the worker process's `asyncio.Runner` (ADR 0011); no business logic in task bodies.
3. **Money and time.** Amounts are integer cents in fields named `*_cents`. Timestamps are timezone-aware UTC.
4. **PostgreSQL is the source of truth** for money, capacity and purchase limits. Limits are computed in the transaction under `pg_advisory_xact_lock`; locks follow the order in `05-async.md`. Redis counters are an optimisation and must always be reconcilable from PostgreSQL.
5. **Outbox.** Domain events are written to `outbox_events` in the same transaction as the state change. Never publish to EventBridge (or the local publisher) from a request handler.
6. **Secrets.** Nothing secret in the repository. `.env.example` holds placeholders only. In AWS, configuration comes from Secrets Manager through IAM roles.
7. **AWS scope.** Use only the services and settings listed in `08-aws.md`. Never add NAT Gateway, Application Load Balancer, Amazon MQ, ElastiCache, OpenSearch Serverless, Lambda@Edge, AppSync, WAF, Multi-AZ or multi-region resources. Lambdas run outside the VPC. EC2 accepts inbound traffic only from the API Gateway VPC link.
8. **Two kinds of JWT.** Cognito session tokens (`RS256`, JWKS, `iss`, `client_id`, `token_use`) and ticket QR tokens (`EdDSA`, `typ=tl-ticket+jwt`, `iss=ticketlab`, `aud=ticketlab-door`, `kid`). Algorithms are always fixed. Never share keys, verifiers or claim handling between them.
9. **Python quality.** Type hints everywhere, `mypy --strict` on `app/`, ruff for lint and format, no bare `except`, no `print` (structured logging as in `docs/spec/14-logging.md`).
10. **TypeScript quality.** Strict mode, no `any`, API types generated from OpenAPI and never written by hand.
11. **Tests ship with the code.** Every endpoint, task and Lambda handler gets tests; every port gets a contract test over both adapters. The twelve MVP scenario tests in `09-roadmap.md` must stay green.
12. **Security baseline.** Every object access checks ownership or assignment (404 otherwise). Request models use `extra="forbid"` and bounded fields. Never log tokens, QR payloads, presigned URLs or personal data. Never render untrusted HTML; escape user text before ReportLab and CSV. Purchase limits count per identity and payment method, never per account. Users are `users.id` (UUIDv7); the token's (`iss`, `sub`) only resolves them (F0 in `04-flows.md`) and is never a key, a foreign key, a log field or an account-linking rule by email (S-28). Cite the control ID (S-xx in `11-security.md`) in code comments and tests that implement it.
13. **Logs and errors.** Every state change logs its success ("OK") audit event, every refused security-relevant action its failure event, and every unexpected error exactly one ERROR with the stack trace (`14-logging.md`). Errors are specific `TicketLabError` classes with stable codes rendered as problem details: no generic messages, no internal details, fail closed (`15-errors.md`). Logs, event names, error titles and details are in English.

## Skills, agents and permissions

Project skills live in `.claude/skills/<name>/SKILL.md`, subagents in `.claude/agents/`, permissions in
`.claude/settings.json`. Use them instead of improvising the workflow.

| Need | Skill or agent |
| --- | --- |
| Not sure where to start | `/goals <goal>` (dispatcher) |
| Implement a day of `09-roadmap.md` | `/roadmap-day <n>` |
| Use case across the stack | `feature` |
| Plan, ADR draft or recommendation, before the user sees it | `plan-review-agent` (read-only, two rounds at most; never replaces the user's OK) |
| Endpoint, schema, dependency, service | `backend-endpoint` → `api-contract-agent` |
| New port or AWS adapter | `port-adapter` |
| Celery task, outbox, Redis script | `celery-task` → `async-review-agent` |
| Model or migration | `alembic-migration` → `migration-check-agent` |
| Design or redesign a screen, layout, visual style, UX copy | `ui-design` → `ui-review-agent` |
| React, RTK Query, Redux | `frontend-rtk` (→ `ui-review-agent` when markup or styles changed) |
| Lambda handler or SAM template | `lambda-function` |
| Compose, Dockerfile | `docker-validation` |
| Tests and static checks | `check <area>`; bounded fixes with `test-repair-agent` or `audit-repair` |
| Spec-wide endpoint coverage | `api-endpoint-audit` |
| Security-sensitive diff | `security-review-agent` |
| Python 3.14, dependency or vulnerability check | `/runtime-watch` → `runtime-watch-agent` (read-only, suggests fixes) |
| Any AWS resource or cost question | `aws-cost-guard-agent`, then the user runs `/aws-provision <step>`; after demos `/aws-teardown` |
| Decision outside the spec | `adr` |
| Push to GitHub | the user runs `/release-and-push` |

`/roadmap-day`, `/aws-provision`, `/aws-teardown` and `/release-and-push` run only when the user
invokes them. Agents marked read-only never edit files.

### Global skills

The user's global skills live in `~/.agents/skills/<name>/SKILL.md`. Project skills call them at the
step where they help. If a global skill is not listed by name in the session, read its `SKILL.md`
path directly. **Precedence:** `docs/spec/`, this file and `.claude/rules/` always win; a global skill
supplies technique, never scope, dependencies or architecture.

| Global skill | Used by | For |
| --- | --- | --- |
| `impeccable` | `ui-design`, `ui-review-agent` | Shaping, building, critiquing, auditing and polishing UI |
| `vercel-react-best-practices` | `frontend-rtk`, `ui-review-agent` | React performance rules that apply to a Vite SPA |
| `web-design-guidelines` | `ui-review-agent` | Web Interface Guidelines review (`file:line` findings) |
| `playwright-cli` | `ui-design`, `ui-review-agent` | Screenshots at 375 px and 1280 px, Day 7 demo GIF |
| `fastapi` | `backend-endpoint` | FastAPI idioms (`Annotated`, `lifespan`, response models) |
| `aws-sdk-python-usage` | `port-adapter`, `lambda-function` | boto3 clients, typed errors, paginators, presigned URLs |
| `aws-serverless` | `lambda-function` | SAM, event sources, partial batch responses, cold starts |
| `aws-iam` | `aws-provision`, `lambda-function` | Least-privilege roles and trust policies |
| `aws-observability` | `aws-provision` | CloudWatch log groups, metric filters, alarms and the SNS alert topic; CloudTrail event history (no trail) |
| `aws-billing-and-cost-management` | `aws-cost-guard-agent`, `aws-provision` | Free plan state only (`references/free-tier.md`) |
| `signing-in-to-aws` | `aws-provision` | Missing or expired credentials for the `ticketlab` profile |
| `multi-stage-dockerfile` | `docker-validation` | Dockerfile stage layout |
| `git-commit` | only when the user asks to commit | Conventional Commits from the diff |

Not used here: `django-celery` (Django-specific; `celery-task` covers Celery), `launch-with-aws`,
`aws-deployment`, `aws-containers`, `aws-security`, `aws-ai-ml`, `aws-database`, `aws-storage`,
`connecting-to-data-source`, `aws-sdk-js-v3-usage` and `setup` (services or tools outside
`08-aws.md`). Never call `aws ce` or the Cost Explorer, CUR or Savings Plans references.

## Safety

- Destructive commands (volume removal, `alembic downgrade base`, `DROP`/`TRUNCATE`, Redis flush, `rm -rf`, force push, hard reset) are denied in `.claude/settings.json`. Every `aws`, `sam deploy`, migration, `psql`, `git push` and dependency change asks first. Do not work around a denied command with another spelling.
- Never read, print or edit `.env` files (except `.env.example`), keys, certificates or `~/.aws`. Real environment files are only named `.env`, `.env.local`, `.env.<name>.local` or `.env.aws` (the names denied in `.claude/settings.json`); never put a secret in a file with any other name.
  Search with `rg` (it skips git-ignored and hidden files such as `infra/.env`) or exclude them explicitly (`grep --exclude='.env*'`); never run a recursive `grep` over `infra/` or the repo root, which the deny rules cannot see. Never run `docker compose ... config` without `--quiet` or `--no-interpolate`: it prints the resolved passwords.
- AWS writes: show the exact command, what it creates and its Free plan status, then wait for a yes. One approval per write.
- AWS Free account plan gate: before creating resources, confirm the plan, remaining credits and end date with the user. Never upgrade to a Paid plan. If a step needs it, stop and report.
- Do not quote AWS prices, quotas or Free plan eligibility from memory: check official AWS documentation, give the link and the date (`date -u`), or say the value needs verification. Never call the Cost Explorer API (`aws ce`), which is charged per request.
- Never fabricate test results: report the command and its real output.

## Working style

- Inspect the relevant code, tests and spec before editing; make the smallest change that solves the request.
- For any change touching more than one module, propose a short plan first and name the spec section it implements.
- **Never commit or push on your own initiative**: not after a task, a day, a passing check or a review. The user decides when, normally once everything works locally and every test passes. Until then, leave changes in the working tree and list them in your report. When the user asks, commit only through their `git-commit` skill (Conventional Commits, scope = module name, files staged by path, never `.env*`, keys or build output) and push only through `/release-and-push`; never run `git commit` or `git push` directly.
- A decision not covered by the spec gets an ADR in `docs/adr/NNNN-short-title.md` (context, decision, alternatives, consequences).
- Prefer boring, explicit code over clever abstractions; this repository is read by reviewers assessing judgement.
- Always reply in English, whatever language earlier messages or tool output use. Code, specs, commits and `.claude/` files are in English; user-facing UI text is in Spanish.
- Keep this file under 200 lines. Detail belongs in `docs/spec/`, `.claude/rules/` or a skill.

## Done means

A task is complete only when the behaviour is implemented, the relevant checks ran and passed, the
scenario and security tests are still green, the spec matches the code, and anything unresolved is
reported plainly. Never delete tests, weaken assertions or skip failures to get there.
