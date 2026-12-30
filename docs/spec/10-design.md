# 10 · Design patterns and SOLID

Architecture style: modular monolith with ports and adapters (Cockburn, Hexagonal Architecture),
domain events for side effects, and small Lambdas as event consumers. Patterns are applied only
where they solve a problem the project already has.

References: refactoring.guru design pattern catalogue; Gamma et al., *Design Patterns* (1994);
Fowler, *Patterns of Enterprise Application Architecture* (2002); Hohpe & Woolf, *Enterprise
Integration Patterns* (2003); Evans, *Domain-Driven Design* (2003); Richardson, Transactional Outbox
(microservices.io); Martin, *Clean Architecture* (2017); Liskov & Wing (1994).

## Dependency rule

`app/domain` imports nothing from the project or third parties except the standard library.
`app/services` imports `domain` and `ports` only. The exceptions a port method may raise belong to its
contract and live in `app/ports/errors.py`, so a service can catch them (ADR 0015). Adapters, routers, Celery tasks and infrastructure
depend inwards. Lambdas never import `backend/` code.

## Patterns in use

| Where | Pattern | Implementation rule |
| --- | --- | --- |
| Each external dependency | Adapter | One adapter class per port and runtime (`adapters/local/`, `adapters/aws/`) |
| Choosing adapters by `settings.runtime` | Abstract Factory + composition root | `LocalInfrastructure` and `AwsInfrastructure` build the complete family. `AwsInfrastructure` never registers `DevTokenVerifier`, `dev_subject`, the dev check-in shim, `/auth/dev-token`, the local Lambda runner or `AlwaysPassVerifier`; startup fails (`config.invalid`) if `runtime=aws` and any dev-only setting is on. The fake gateway is the only payment provider, so it is an exception: it is mounted in `aws` only when `fake_gateway_enabled=true`, which is logged at startup (accepted risk in `11-security.md`). From iteration 2 the fake identity provider is the second and last exception, mounted in `aws` only when `fake_kyc_enabled=true`, also logged at startup |
| Shared resources (DB engine, Redis, boto3 clients) | Dependency injection, no Singleton | Created in the FastAPI `lifespan`, stored on `app.state`, provided with `Depends`. No module-level singletons in `backend/`. Lambdas may cache clients in module globals (warm start) |
| Use cases | Service Layer + Repository + Unit of Work | One service class per use case in `app/services/`. The SQLAlchemy session is the unit of work. Repositories map ORM rows to domain entities explicitly. Services see only the Protocols in `app/ports/persistence.py`: `async with transactions() as uow` commits at the end or rolls back. A transaction that writes goes through `audited_change` (`app/services/changes.py`): the service declares its audit events inside, in one call, and they are recorded after the commit; when nobody knows whether it was stored, `commit.outcome_unknown` takes the place of the successes (`14-logging.md`). Only the use cases listed with their reason in `tests/unit/test_audited_transactions.py` open a plain transaction |
| Celery tasks | Command | A task deserialises IDs and calls the same async service the API uses, through the worker process's `asyncio.Runner` (ADR 0011). No business logic in task bodies |
| Reservation lifecycle | Table-driven state machine (not the State pattern) | `Reservation` holds an allowed-transitions table; `confirm()`, `expire()`, `cancel()` raise `InvalidReservationTransition` otherwise |
| Reserve → pay → issue | Choreographed saga | Compensations: release `held` on expiry, simulated refund on late approval |
| Domain events | Transactional Outbox + Polling Publisher | Written in the same transaction as the change; one Beat process relays |
| Event consumers | Observer (publish/subscribe), Idempotent Receiver | Consumers never assume order; dedupe by event id; OpenSearch uses external versioning |
| Messaging failures | Dead Letter Channel, Guaranteed Delivery | RabbitMQ DLX + `acks_late`; SQS DLQ |
| Request checks | Chain of Responsibility | Middlewares: request id → origin header → client address → host → body guard; then one FastAPI dependency per route, `require_caller(policy, role)`: IP bucket → authentication → identity bucket → role; ownership in the service |
| Catalogue cache | Caching Proxy / Decorator | `CachedEventReader` wraps `EventReader`; services do not know about the cache |
| Payment webhook | Anti-Corruption Layer + Adapter | Payload validated and translated into a domain `PaymentResult` before reaching the service |
| Identity provider (iteration 2) | Adapter + Anti-Corruption Layer | `IdentityVerifier` port with `FakeIdentityVerifier` today and a real provider adapter later; the identity webhook payload is validated and translated into a domain `IdentityResult` before reaching the service, so a provider's vocabulary never enters the domain (S-29) |
| Search | CQRS (read model) | OpenSearch is the read model; organiser screens always read PostgreSQL |
| Frontend auth | Strategy | `AuthProvider` interface: `CognitoAuthProvider`, `DevAuthProvider`, chosen at build time |
| Anti-bot checks on queue and reservation | Chain of Responsibility (extended) | MVP adds `AbandonmentGuard`; iteration 2, for queued events only, runs `IdentityLevelGuard → IdentityCutoffGuard → AdmissionGuard → AbandonmentGuard → RiskGuard (→ HumanChallenge)`; chain built per route by a factory (`12-bot-defense.md`) |
| Risk scoring and human verification (iteration 2) | Strategy + Adapter | `RiskPolicy` (`DefaultRiskPolicy`, `StrictOnSaleRiskPolicy`); `HumanVerifier` port with `TurnstileVerifier` (aws) and `AlwaysPassVerifier` (local only) |
| Capacity | Atomic conditional update | `UPDATE ... SET held = held + :q WHERE id = :id AND sold + held + :q <= capacity` |
| Enqueueing tasks from services | Adapter (Gateway) | `TaskDispatcher` port with one method per task; the Celery adapter only publishes and never imports `app.worker` (ADR 0015) |

## Patterns rejected

| Pattern | Reason |
| --- | --- |
| State (class per state) | Four stable states; refactoring.guru flags it as overkill in that case |
| Singleton | Hides dependencies and hurts testing; use DI |
| Builder for the ticket PDF | One input shape; a function is enough |
| Mediator | No complex peer-to-peer collaboration |
| Event Sourcing | Adds replay and event versioning without serving the goals; the outbox suffices |
| Microservices | Would split one transaction across databases |
| Protection Proxy around `ReserveTickets` | Would duplicate the dependency chain that already guards the route |

## SOLID rules

| Principle | Rule in this repo |
| --- | --- |
| Single responsibility | Routers translate HTTP; services orchestrate; domain decides; adapters talk to the outside; tasks only invoke services |
| Open/closed | Domain exceptions declare `code` and `http_status` as class attributes; `app/api/errors.py` has one generic handler, never an `if/elif` chain |
| Liskov substitution | Every port has a contract test suite in `tests/contract/` parameterised over its local and AWS adapters (AWS side via moto where possible). Both adapters must raise the same exceptions and honour the same expiry semantics |
| Interface segregation | Ports are per consumer: `EventReader`, `EventSearch` (query only), `NotificationReader` (API) vs. indexing and notification writing that live only in Lambdas; `DoorAccessRegistry` for staff assignments |
| Dependency inversion | Services depend on `typing.Protocol` ports; `app/domain` never imports SQLAlchemy, Pydantic, boto3 or FastAPI |

Do not over-apply: SOLID matters at boundaries that change (infrastructure, events, payment
provider). Internal helpers do not get a `Protocol`.
