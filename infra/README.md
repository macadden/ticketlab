# TicketLab infrastructure

How to run the local stack and, from week 2, how to build and tear down the AWS environment. Every
console step is written here in order, together with its teardown (`.claude/rules/infra.md`).

## Local development

### Prerequisites

- Docker Desktop with Docker Compose v2.
- [uv](https://docs.astral.sh/uv/) (it installs the pinned CPython from `backend/.python-version`).
- GNU Make (the macOS default, 3.81, is enough).
- **Intel Macs only: a Rust toolchain** (`rustup`, <https://rustup.rs>). `cryptography` ships no
  macOS x86_64 wheels since 49.0.0, so `uv sync` builds it from source there. `lambdas/` needs it today and `backend/` from Day 4; without Rust the
  `lambdas/` project (and `backend/` from Day 4, `pyjwt[crypto]`) cannot be installed. Apple Silicon Macs, Linux, CI
  and the Docker images use prebuilt wheels. This exception is recorded in
  `docs/spec/13-runtime.md` ("Version floors").

### First run

1. `cp infra/.env.example infra/.env` and replace every `change-me` with a long random value
   (`openssl rand -hex 24`; `openssl rand -hex 32` for `TICKETLAB_IDENTITY_PEPPER` and
   `TICKETLAB_JWT_DEV_SECRET`, which need at least 32 characters). `infra/.env` is git-ignored; never commit it.
2. `make up` builds the backend image and starts `postgres`, `redis`, `rabbitmq`, `api`,
   `worker-default`, `worker-payments` and `beat`, waiting until every healthcheck passes. On the first start of an empty
   PostgreSQL volume, `scripts/bootstrap_db_roles.sql` creates `ticketlab_migrator` and
   `ticketlab_app` (S-11).
3. `curl http://localhost:8000/api/v1/health/ready` answers `{"status":"ready"}`.
4. `make down` stops the stack and keeps the volumes.

Migrations run from the host as `ticketlab_migrator`; only that command gets the DDL password
(the `api`, worker and `beat` containers never receive it, S-11):

```sh
cd backend
TICKETLAB_RUNTIME=local TICKETLAB_DB_HOST=127.0.0.1 TICKETLAB_DB_PORT=<host port> \
  TICKETLAB_DB_APP_PASSWORD=... TICKETLAB_DB_MIGRATOR_PASSWORD=... \
  TICKETLAB_REDIS_PASSWORD=... TICKETLAB_RABBITMQ_PASSWORD=... \
  TICKETLAB_IDENTITY_PEPPER=... uv run alembic upgrade head
```

Celery workers on a Mac run through compose (`worker-default`, `worker-payments`), never directly on macOS: billiard
starts prefork children with `spawn` there and every task fails. `FORKED_BY_MULTIPROCESSING=1` was
tested and does not fix it, and no other workaround is confirmed. Compose workers run Linux and fork
(R-05 note in `docs/spec/13-runtime.md`). Running the API or Alembic on the host is fine.

Published ports bind to `127.0.0.1` only: API 8000, PostgreSQL 5432, RabbitMQ management UI 15672.
If another local service already uses one (for example a system-wide PostgreSQL on 5432), set
`TICKETLAB_API_HOST_PORT`, `TICKETLAB_POSTGRES_HOST_PORT` or `TICKETLAB_RABBITMQ_UI_HOST_PORT` in
`infra/.env`; containers still talk to each other on the default ports.
Redis and the AMQP port are reachable only inside the Docker network (S-12).

### Replacing a queue

RabbitMQ never changes the arguments or type of an existing queue: a worker that declares it
differently exits with 406 `PRECONDITION_FAILED`. The queue has to be deleted first, which loses its
messages.

Reservation timers wait in `expiry_wait` and `expiry_tick` and move to `default` when their time is up
(ADR 0016). While `default` does not exist, RabbitMQ drops the ones that expire, and deleting a wait
queue drops all of its timers. `sweep_expired_reservations` finds those holds once the stack is up again,
so they only end later. `sweep_unapplied_payments` does the same for the messages of `payments`.

Needed once after Day 3A, because the old `default` queue has no dead-letter exchange. Run each step
from the repository root, in the same zsh or bash, and go on only when it succeeds. Every step can be
repeated.

1. Stop what uses the queue and start RabbitMQ alone:

   ```sh
   C=(docker compose -f infra/compose.local.yml)
   "${C[@]}" stop api worker-default worker-payments beat && "${C[@]}" up --detach --wait rabbitmq
   ```

2. Look at the queues:

   ```sh
   "${C[@]}" exec rabbitmq rabbitmqctl list_queues --vhost ticketlab name arguments messages
   ```

3. Delete the old one:

   ```sh
   "${C[@]}" exec rabbitmq rabbitmqctl delete_queue --vhost ticketlab default --if-empty
   ```

   "No such queue was found" means there is nothing to delete: go on. "Not empty" means it holds
   messages; right after Day 3A they can only be `noop` ones. If they can be lost, empty it and
   repeat this step:

   ```sh
   "${C[@]}" exec rabbitmq rabbitmqctl purge_queue --vhost ticketlab default
   ```

4. Only after the delete succeeded, `make up`. Repeat step 2: it now shows `default`, `payments` and
   `tickets` with `x-dead-letter-exchange`, `expiry_wait` and `expiry_tick` with `x-message-ttl`, plus
   `periodic` and `dead_letter`, without arguments.

The roles are created only on an empty volume. After changing the database passwords in
`infra/.env`, the existing roles keep their old passwords until the volume is recreated, which
deletes all local data: do that deliberately, never as a routine step.

## AWS

Written during week 2 (`/aws-provision`), with a teardown step for every resource.
