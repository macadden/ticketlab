# 0015 · Task dispatch port with a producer-only Celery adapter

- Status: accepted
- Date: 2026-12-28

## Context

Services enqueue tasks after their transaction commits (`04-flows.md`), but they may import only
`app/domain` and `app/ports` (`10-design.md`), and no port existed for it. Celery's publish blocks,
and its defaults neither bound the time it takes nor report a message the broker lost. Measured on
the pinned versions (Celery and kombu 5.7.0, RabbitMQ 4.3.9):

- publisher confirms alone do not reveal a missing queue: RabbitMQ confirms the message and drops it;
- under a memory alarm a publish without socket timeouts never returns;
- the first publish after a broker restart fails, because only using the pooled connection shows it
  is dead;
- with a result backend, sending a task also contacts Redis and waits for it when it is down.

A service that calls a port after its commit also has to handle that port failing, and two pieces were
missing for that. The exception every adapter raises, `DependencyUnavailable`, lived in
`app/infrastructure/errors.py`, which services cannot import, so none could catch it. And a service
that catches it had no way to report it: `AuditTrail` records business events, not dependency
failures, and services do not log.

## Decision

**Dispatch.** Services use the `TaskDispatcher` port: async, one typed method per task, raising
`DependencyUnavailable` when the broker cannot take the message. Each service decides what that
means for its use case. One adapter, `CeleryTaskDispatcher`, serves `local` and `aws`, plus an
in-memory fake.

- It publishes by task name and never imports `app.worker`. Its Celery app is producer-only: never
  the process's current app, no result backend, created in `Infrastructure.start()` from the loaded
  settings and closed in `aclose()`, which also removes its pools from kombu's process-global
  registry. A closed pool left there would be handed to the next app with the same settings. For
  the same reason a process holds one live dispatcher.
- Queues, dead-letter exchange, routing and common configuration live in one module,
  `app/infrastructure/celery_config.py`, used by the worker and the producer.
- Every publish uses confirms, `mandatory=True`, one immediate retry, 1 s connect, confirm and
  socket timeouts and a 5 s overall limit, on the adapter's own 4 threads. The socket timeouts are
  set only on the producer: on the worker they would cut its idle consumer connection.
- A timeout is an unknown outcome and is reported as a failure. The message may still arrive; a
  duplicate is harmless because tasks are idempotent.
- The adapter writes the header `ticketlab_correlation_id` from the bound `correlation_id`, or
  `request_id` when there is none. The worker binds it before each task, or a new id when the header
  is missing or not a UUID.

**`DependencyUnavailable` and its base `InfrastructureError` move to `app/ports/errors.py`.** The
exception a port method raises is part of its contract, like its return type, so it belongs with the
interfaces: adapters raise it, services may catch it, and the dependency rule needs no exception.
Every other infrastructure error stays in `app/infrastructure/errors.py`, because no service should
catch it: a `TransactionAborted` or an `IntegrationError` must fail the use case.
`app/infrastructure/errors.py` re-exports the two moved classes.

**Services that absorb a failure report it through the `FailureLog` port**, whose one method is
`handled(error: InfrastructureError)`. After the commit the use case has succeeded, so the failure
cannot be raised; without a log line it would be invisible (S-27). It writes the same line the API
writes for that error, once, through `log_handled_error`. The parameter type keeps it minimal: it
takes no message, level or fields, so it cannot become a general logger. A service that raises the
error never calls it, or the failure would be logged twice.

## Alternatives considered

- Dispatch through the outbox: up to 10 s more delay per task, and the sweep already recovers lost
  expiry messages.
- A generic `enqueue(name, args)`: loses type checking and hides which tasks a service uses.
- Importing the worker's Celery app: couples the API to `app.worker` and to import-time state.
- `asyncio.to_thread`: stuck publishes would fill the executor shared with everything else.
- A `before_task_publish` signal for the correlation id: process-global, and Celery hides and drops
  a header called `correlation_id`; the explicit header survives retries.
- Allowing services to import `app/infrastructure/errors.py`: breaks the dependency rule for one
  class and exposes errors no service should catch.
- A result value instead of an exception: every caller could ignore it silently.
- Letting services use `structlog`, or adding the failure to `AuditTrail`: the first opens free-form
  logging in services; the second mixes dependency failures into the business audit trail.
- Logging inside the adapter: it does not know whether the service absorbs or raises the error, so a
  raised one would be logged twice.

## Consequences

- Broker failures are visible and bounded, and services are tested without a broker.
- Each new task needs a port method, a route and a contract test.
- A message can be published twice, so tasks must stay idempotent.
- A stuck broker can hold the 4 threads: further publishes fail at the 5 s limit instead of queueing.
- Changing a queue's arguments means deleting the queue first (`infra/README.md`).
