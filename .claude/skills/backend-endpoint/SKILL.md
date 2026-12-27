---
name: backend-endpoint
description: Use when adding or changing a FastAPI route, request or response schema, dependency, service or domain rule in backend/. Enforces the TicketLab layering, dependency chain, problem-details errors and tests.
---

# Backend Endpoint

0. For FastAPI idioms (dependencies, `lifespan`, `response_model`, typing with `Annotated`, testing) consult the global `fastapi` skill. TicketLab rules take precedence on any conflict: layering, ports and adapters, no singletons, `extra="forbid"`, the dependency chain and problem-details errors. Ignore its tooling suggestions that conflict with the pinned stack: TicketLab uses mypy (not `ty`), SQLAlchemy 2 (not SQLModel), `*_cents` integers (never `float` money) and no `app.frontend()` (the SPA is served by Vite locally and S3 + CloudFront on AWS).
1. Read the endpoint row in `docs/spec/06-api.md` and the flow in `04-flows.md`. Preserve existing routes and response shapes unless the change is intentional and the spec is updated.
2. Layering: router in `app/api/v1/` → one service in `app/services/` → domain in `app/domain/`. The router parses, calls, maps. No SQL, no business rules, no boto3 or Redis in the router or the service (ports only).
3. Schemas in `app/api/v1/schemas/`, defined at module level (R-02 in `13-runtime.md`): one request and one response model per operation, ids typed `uuid.UUID`, `ConfigDict(extra="forbid")`, bounded `str`, `int` and list fields, `*_cents` integers, aware UTC datetimes. Never return ORM objects.
4. Route: explicit `response_model`, `status_code` and documented error statuses.
5. Dependencies from `app/api/deps.py`, through `require_caller(policy, role)`, which runs IP bucket → authentication → identity bucket → role after the middlewares (request id, `X-Origin-Verify`, client address, `Host`, body guard); ownership or assignment is checked in the service. Pick the `RateLimitPolicy` of the route's row in `06-api.md`. Add the route to `AWS_ROUTES` in `tests/security/test_s15_docs_disabled.py`. Reservations add `AbandonmentGuard`; iteration 2 adds the queue guards.
6. Errors: raise the specific `TicketLabError` subclass from `docs/spec/15-errors.md` (add a catalogue row and class for a new client-visible situation); the single handler in `app/api/errors.py` renders problem details with `request_id`. Declare the route's error statuses in `responses=` with the `Problem` model. Invisible resources are 404. Security checks fail closed.
7. Side effects that other components react to are outbox events written in the same transaction.
8. Logging per `.claude/rules/logging-and-errors.md`: the service records the success audit event and each refusal through the injected `AuditTrail`, with constant event names from `docs/spec/14-logging.md`; never tokens, emails, presigned URLs, bodies or user text.
9. Tests: happy path, 401, 404 for another user's resource, 404 for a well-formed unknown UUID, 422 for a malformed id, 422 for an extra or out-of-range field, and the specific conflict (409) or limit (429) paths. Assert the exact problem `code` and the audit events through `InMemoryAuditTrail`. Security tests go in `tests/security/` named after the control.
10. Validate: `cd backend && uv run pytest tests/<area> -q`, `uv run ruff check .`, `uv run mypy app`. Then delegate to `api-contract-agent` if the frontend consumes the route.
