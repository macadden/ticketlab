---
name: docker-validation
description: Use when changing infra/compose.local.yml, infra/compose.aws.yml, Dockerfiles, entrypoints, healthchecks, ports, volumes or environment wiring in TicketLab.
---

# Docker Validation

1. Read `.claude/rules/infra.md` and the service list in `docs/spec/02-architecture.md`.
2. Structure check without starting anything: `docker compose -f infra/compose.local.yml config --quiet` and the same for `compose.aws.yml`.
3. Local stack: PostgreSQL 16, Redis 7, RabbitMQ (management), MinIO (port 9000 published for presigned URLs, CORS for the Vite origin), OpenSearch single node, DynamoDB Local; each has a healthcheck and app containers use `depends_on: condition: service_healthy` (`depends_on` alone does not mean ready). `../lambdas` is mounted read-only at `/lambdas` in `api`, `worker-*` and `beat`; `AWS_ENDPOINT_URL_DYNAMODB` points at DynamoDB Local.
4. AWS stack: `api`, three workers (`default`, `payments`, `tickets`), exactly one `beat`, `rabbitmq`, `redis`; no database container; only `api` publishes a port (8000); RabbitMQ and Redis require passwords; Celery concurrency 1/1/2 with `--max-memory-per-child`; memory limits fit a 2 GB instance with headroom (plus the 2 GB swap file); no `/lambdas` mount.
5. Images: pinned tags (never `latest`), non-root user, multi-stage build with `uv sync --frozen --no-dev` from the committed lock file, no secrets in build args or layers. When writing or restructuring a Dockerfile, follow the stage layout of the global `multi-stage-dockerfile` skill, keeping `uv` (never `pip`) and the pinned `python:3.14.<patch>-slim-<release>` base from `.claude/rules/infra.md`.
6. Environment: variable names match `.env.example`; never read or print real `.env` files.
7. Image build check when requested: `docker compose -f infra/compose.local.yml build <service>`.
8. Never run `down -v`, remove volumes or prune. Do not start long-lived services unless asked.
9. Report missing Docker, failing interpolation, port or healthcheck problems precisely.
