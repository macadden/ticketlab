# 02 · Architecture

A modular FastAPI monolith on EC2 plus six Lambda functions: three that serve the product (check-in,
notifications, search indexing) and three Cognito triggers (`pre_signup`, `post_confirmation`, `pre_token`). The transactional core (events,
reservations, orders, tickets) needs PostgreSQL transactions, so it lives in FastAPI. Work that is
naturally serverless (door check-in, notifications, search indexing) lives in Lambda.

## Components

```mermaid
flowchart TB
  browser[Browser: React + TS SPA]
  cf[CloudFront]
  s3[(S3: front, posters, PDFs)]
  apigw[API Gateway HTTP API<br/>throttling · JWT authorizer on /checkin]
  cloudmap[Cloud Map]
  cognito[Cognito User Pool]
  subgraph ec2[EC2 t3.small · Docker Compose · no public inbound]
    api[FastAPI]
    rabbit[RabbitMQ]
    redis[Redis]
    workers[Celery workers + Beat]
  end
  rds[(RDS PostgreSQL)]
  secrets[Secrets Manager]
  eb[EventBridge bus 'ticketlab']
  sqs[SQS + DLQ]
  lnotif[Lambda notifications]
  lindex[Lambda search_indexer]
  lcheck[Lambda checkin]
  lsignup[Lambda pre_signup]
  lconfirm[Lambda post_confirmation]
  ltoken[Lambda pre_token]
  ddb[(DynamoDB: checkins, door_access, notifications, identities)]
  os[(OpenSearch Service)]

  browser --> cf
  cf -->|default| s3
  cf -->|/api/* and /checkin · X-Origin-Verify| apigw
  apigw -->|/api/* · private VPC link| api
  apigw -.resolves instance.-> cloudmap
  apigw -.validates JWT.-> cognito
  browser -.Managed Login · PKCE.-> cognito
  cognito -.sign-up.-> lsignup -->|GetItem identities| ddb
  cognito -.email confirmed.-> lconfirm -->|PutItem identities| ddb
  cognito -.token issue.-> ltoken
  apigw -->|/checkin| lcheck --> ddb
  api --> rabbit --> workers
  api --> redis
  workers --> redis
  api --> rds
  workers --> rds
  api --> os
  api -->|door assignments| ddb
  api --> s3
  workers --> s3
  api -.reads at startup.-> secrets
  workers -->|outbox relay| eb
  eb --> sqs --> lnotif --> ddb
  eb --> lindex --> os
  api -->|GET /me/notifications| ddb
```

CloudFront is the single entry point: the default behaviour serves the SPA from S3, and both
`/api/*` and `/checkin` go to API Gateway, which is the single door of the API. `/api/*` continues
through a private VPC link (instance resolved through Cloud Map) to FastAPI on EC2; `/checkin` goes
to a Lambda outside the VPC. EC2 has no inbound rule from the internet. Same origin everywhere, so
no CORS. Rationale and threat model: `11-security.md` (S-01).

## Ports and adapters

Business logic depends on interfaces in `backend/app/ports/`. `settings.runtime` (`local` | `aws`)
(required, no default: a missing or unknown `TICKETLAB_RUNTIME` fails startup) selects one of two Abstract Factories, `LocalInfrastructure` or `AwsInfrastructure`, in
`app/infrastructure/container.py` (the composition root: the shared base and `build_infrastructure`;
the families live in `local_infrastructure.py` and `aws_infrastructure.py`, each imported only for its
runtime, so an `aws` process never loads `app.adapters.local`). Patterns and SOLID rules: `10-design.md`.

Every port method that does I/O is `async def`. Services are async and are shared by the API and the
Celery workers (see "Execution model" below). Adapters built on blocking SDKs (boto3, the local
publisher that calls Lambda modules) run the blocking call in a worker thread with
`asyncio.to_thread`, never directly on the event loop. The one exception is `CeleryTaskDispatcher`,
which uses its own 4 threads so that publishes stuck on a blocked broker never fill the shared
executor (ADR 0015). OpenSearch uses the async client of
`opensearch-py` (SigV4 with `AWSV4SignerAsyncAuth` in `aws`).

| Port | Responsibility | Local adapter | AWS adapter |
| --- | --- | --- | --- |
| `FileStorage` | Presigned POST/GET, head and delete objects | MinIO via boto3: server calls use `s3_endpoint_url` (`http://minio:9000`), presigned URLs are signed for `s3_public_endpoint_url` (`http://localhost:9000`) so the browser can reach them | S3, regional virtual-hosted URLs (`https://<bucket>.s3.us-east-1.amazonaws.com`, the host allowed by the CSP) |
| `EventPublisher` | Publish domain events from the outbox | In-memory publisher that calls the matching consumers | EventBridge `PutEvents` |
| `EventSearch` | Query the search index (indexing lives only in the `search_indexer` Lambda) | OpenSearch container | OpenSearch Service (SigV4) |
| `NotificationReader` | Read and mark notifications (writing lives only in the `notifications` Lambda) | DynamoDB Local | DynamoDB |
| `DoorAccessRegistry` | Grant and revoke `door_access` items | DynamoDB Local | DynamoDB |
| `SecretsProvider` | App secrets and DB credentials | `.env` file | Secrets Manager (`ticketlab/app` and `ticketlab/edge`, `08-aws.md`) |
| `TokenVerifier` | Verify session JWTs and return a `Principal` (`issuer`, `subject`, `email`, `email_verified`, `groups`) | `DevTokenVerifier` (HS256, `iss = urn:ticketlab:dev`) | `CognitoTokenVerifier` (RS256, JWKS) |
| `TicketSigner` | Sign QR tokens | Ed25519 key from `.env` | Ed25519 key from Secrets Manager |
| Persistence: `Transactions`, `UnitOfWork`, `UserRepository`, `EventRepository`, `ReservationRepository`, `PaymentRepository`, `TicketRepository`, `Outbox` (`app/ports/persistence.py`) | One transaction per use case and the repositories inside it | SQLAlchemy on PostgreSQL (`app/infrastructure/db/unit_of_work.py`) | The same classes on RDS |
| `TaskDispatcher` | Enqueue a task after commit, one typed method per task (`expire_reservation(reservation_id, *, delay)`, `process_payment(payment_id)`); raises `DependencyUnavailable` (ADR 0015); the adapter picks the wait queue from the delay (ADR 0016) | `CeleryTaskDispatcher` (RabbitMQ) | Same class |
| `StockCounter` | The `stock:*` counters; `initialise(available)` sets only the missing ones; `reserve(units)` takes all or nothing; `release(units)` skips missing ones and writes a new release marker. Never repeated after an unknown outcome. `marker`, `correct` and the reconcile lock are only for `reconcile_stock` (ADR 0017) | `RedisStockCounter` | Same class |
| `AbandonmentCounter` | S-23: `record(event_id, identity_hash)` counts one abandoned reservation, never repeated; `cooldown_s(...)` is the time left of the penalty, 0 when there is none | `RedisAbandonmentCounter` | Same class |
| `FailureLog` | Report a dependency failure that a service absorbs (`handled(error)`); never a general logger (ADR 0015, `15-errors.md`) | `StructlogFailureLog` | Same class |
| `PaymentGateway` | `redirect_url(payment_id)`: where the buyer pays; no I/O; raises `DependencyUnavailable` while `fake_gateway_enabled` is false | `FakePaymentGateway` | Same class |
| `IdentityVerifier` (iteration 2) | `start_verification(user_id, dni) -> VerificationSession` (`{verification_id, redirect_url}`); the result arrives through the signed identity webhook (F9) | `FakeIdentityVerifier` (`/fake-kyc` router, only with `fake_kyc_enabled`) | Same fake provider; a real provider adapter is future work |
| `AuditTrail` | Record audit events (`14-logging.md`) | `StructlogAuditTrail` (stdout) | `StructlogAuditTrail` (stdout → CloudWatch through `awslogs`) |

`app/ports/errors.py` holds the exceptions that are part of these contracts: `DependencyUnavailable`,
which any port method that does I/O may raise, and its base `InfrastructureError` (ADR 0015).

## Local execution of the Lambda handlers

Lambdas never import `backend/` code, but in `local` mode the backend runs the handlers of
`checkin`, `notifications` and `search_indexer` in-process, so the whole flow works without AWS:

- `infra/compose.local.yml` mounts `../lambdas` read-only at `/lambdas` in the `api`, `worker-*` and
  `beat` containers. `app/adapters/local/lambda_runner.py` loads `/lambdas/<name>/handler.py` with
  `importlib.util.spec_from_file_location` under a private module name, and only when
  `runtime=local`; `AwsInfrastructure` never imports it.
- Callers: the local `EventPublisher` (invoked by `relay_outbox`) calls `notifications` and
  `search_indexer` with the same event shapes EventBridge and SQS would deliver
  (`lambdas/events/*.json`); the `POST /api/v1/dev/checkin` shim calls `checkin` (F4 step 7).
  Handlers are synchronous, so the adapter calls them through `asyncio.to_thread`.
- Configuration: every handler reads its settings from environment variables through a small
  `config.py`. With `TICKETLAB_RUNTIME=local` it reads `ORIGIN_VERIFY_SECRET`, `QR_PUBLIC_KEYS`
  (JSON `{kid: PEM}`) and `IDENTITY_PEPPER` from the environment and uses `OPENSEARCH_URL` without
  SigV4; otherwise it reads `ticketlab/edge` from Secrets Manager. DynamoDB Local is reached through
  boto3's standard `AWS_ENDPOINT_URL_DYNAMODB` variable set in the compose file.
- Dependencies: everything a handler imports (boto3, pydantic, pyjwt with cryptography,
  opensearch-py) is also a backend dependency, at a version compatible with each
  `lambdas/<name>/requirements.txt`. `make lambdas-deps-check` compares them.
- Lambda tests run in their own uv project, `lambdas/pyproject.toml` (Python 3.14, dev-only:
  pytest, moto and the union of the functions' requirements): `cd lambdas && uv run pytest <name>/tests`.
  Each function still ships its own pinned `requirements.txt` for SAM.

## Execution model: one async service layer for the API and the workers

Services are written once, as `async` use cases, and the Command rule (a task calls the same service
the API uses) depends on that:

- API: uvicorn event loop, async SQLAlchemy engine on asyncpg, one session per request.
- Celery workers (prefork pool): a `worker_process_init` signal creates, per child process, one
  `asyncio.Runner`, and inside it the async engine, the Redis client and the adapters through
  `LocalInfrastructure` or `AwsInfrastructure`. Each task body is
  `runner.run(service.execute(...))`; `worker_process_shutdown` disposes the engine and closes the
  runner. Engines and clients are never created at import time and never shared across processes.
- Alembic uses the async `env.py` template on asyncpg. There is no psycopg dependency.
- Beat only schedules; it never opens a database connection.

The decision and its alternatives are recorded in ADR 0011.

## Local vs AWS mapping

| Piece | Local (week 1) | AWS (week 2) |
| --- | --- | --- |
| Frontend | Vite dev server with proxy for `/api` and `/checkin` | Static build in S3 behind CloudFront |
| API | `api` container (uvicorn) | Same container on EC2, reached only through API Gateway + VPC link |
| Celery workers + Beat | `worker-*`, `beat` containers | Same containers on EC2 |
| RabbitMQ | `rabbitmq:management` container | Container on EC2 |
| Redis | `redis` container | Container on EC2 |
| PostgreSQL | `postgres` container | RDS db.t4g.micro, private subnet |
| Files | MinIO | S3 + CloudFront |
| Search | OpenSearch container | OpenSearch Service, one t3.small.search node |
| Auth | Dev JWT issuer (HS256) with the same claims; `sub = dev_subject(email)` | Cognito User Pool (RS256) with `pre_signup` and `pre_token` triggers |
| Domain events | In-memory publisher → Celery | EventBridge → SQS / Lambda |
| Check-in, notifications | DynamoDB Local + handlers as modules | Lambda + DynamoDB |
| API entry | Vite proxy (same origin) | CloudFront → API Gateway → VPC link (Cloud Map) |
| Secrets | `.env` | Secrets Manager |

## Identity and data flow, local and AWS

One identity model in both environments: the token says who signed in (`iss`, `sub`), PostgreSQL says
who that is in TicketLab (`users.id`, UUIDv7). Only the issuer and the transport change (ADR 0010,
F0 in `04-flows.md`).

| Step | Local | AWS | Identity that travels |
| --- | --- | --- | --- |
| Sign-in | `/dev-login` → `POST /api/v1/auth/dev-token` | Managed Login, Authorization Code + PKCE, scopes `openid email`; `pre_signup` on sign-up, `post_confirmation` when the email is verified, `pre_token` on every token issue | Access token with `iss`, `sub`, `email`, `email_verified`, `cognito:groups` |
| Token storage | Memory only (`DevAuthProvider`) | Memory only (`oidc-client-ts` with `InMemoryWebStorage`) | — |
| Front → API | Vite proxy, `/api/*` → `localhost:8000` | CloudFront → API Gateway → VPC link → FastAPI | `Authorization: Bearer <access token>` |
| Caller resolution | `DevTokenVerifier` → `Principal` → `users` by (`iss`, `sub`) | `CognitoTokenVerifier` → `Principal` → `users` by (`iss`, `sub`) | From here on, only `users.id` |
| Front's view of the user | `GET /me` → `{id, email, roles}` | Same | `users.id`; the front never reads `sub` |
| Business data and audit | PostgreSQL rows (`organizer_id`, `buyer_id`, `holder_id`, `staff_id`), `actor_id` in logs | Same | `users.id` |
| Outbox → consumers | In-memory publisher → handler modules | EventBridge → SQS → Lambdas | `users.id` in payloads (`buyer_id`, `holder_id`) |
| Notifications | DynamoDB Local, PK `user_id` | DynamoDB, PK `user_id` | `users.id` |
| Door check-in | Vite proxy `/checkin` → `POST /api/v1/dev/checkin` shim → `checkin` module | CloudFront → API Gateway (JWT authorizer) → `checkin` Lambda | Token `sub` → `door_access` SK `staff_subject`; the item gives `staff_id` (`users.id`) |
| Logout | Drop the dev token | `/oauth2/revoke` (refresh token), then `/logout` | — |

## Why each technology sits where it does

- **FastAPI**: the API is I/O bound (PostgreSQL, Redis, S3); async pays off, and Pydantic schemas
  feed the OpenAPI document that generates the frontend types.
- **RabbitMQ as broker**: acknowledgements, separate queues per criticality, dead-lettering. Redis
  could be a broker, but learning RabbitMQ is a goal and it is the more robust choice.
- **Redis**: ephemeral state only — stock counters, per-buyer limits, rate limiting, catalogue cache,
  Celery results. Never a source of truth.
- **PostgreSQL**: source of truth for money and capacity.
- **DynamoDB**: key-value access with high write rates and no joins; conditional writes give
  "one QR, one entry" without locks.
- **EventBridge + SQS**: decouple "something happened" from "who reacts"; SQS adds buffering and
  retries for the notifications Lambda.
- **Lambda for check-in**: validates by signature and a `door_access` lookup, touches neither
  PostgreSQL nor the VPC, so the door keeps working even if EC2 is down.
- **API Gateway for the whole API**: HTTPS from CloudFront, a private VPC link to EC2, route
  throttling and access logs, and the JWT authorizer for check-in.

## Backend package layout

```
backend/
  .python-version        # 3.14 patch pin (13-runtime.md)
  pyproject.toml         # uv project
  uv.lock
  app/
    main.py              # FastAPI app factory
    api/v1/              # routers + schemas/
    api/deps.py          # session, current user (Principal → users.id), roles, rate limit
    api/errors.py        # TicketLab exceptions → problem details (15-errors.md)
    api/middleware.py    # request id and access log, origin, client address, host, body guard
    domain/              # entities and rules, no IO
    services/            # use cases: ReserveTickets, ConfirmPayment...
    ports/               # Protocols
    adapters/local/
    adapters/aws/
    infrastructure/      # settings, db (models, sessions, alembic), redis, container, logging/ (14-logging.md)
    worker/              # celery_app.py, tasks/, beat schedule
    graphql/             # iteration 2
  tests/
    unit/  contract/  api/  integration/  e2e/  security/  logging/  runtime/
  Dockerfile
```
