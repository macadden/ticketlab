# 0018 · Beat messages go to their own queue, without dead-lettering

- Status: accepted
- Date: 2026-12-29

## Context

Beat sends `sweep_expired_reservations` every 60 s and `reconcile_stock` every 5 minutes. If no worker runs
for an hour, 72 messages wait, and the worker that comes back runs the same sweep 60 times. They should
expire.

Measured on the pinned versions (Celery and kombu 5.7.0, RabbitMQ 4.3.9): `expires` on a Beat entry sets both a
header, which makes a worker discard a late message, and the AMQP `expiration`, which makes RabbitMQ
expire it. Every work queue has `x-dead-letter-exchange=dlx`, so on `default` the expired messages went to
`dead_letter`: an hour without a worker would leave about 72 there, among the real failures, in a queue
without a limit.

## Decision

A new durable queue, `periodic`, with no dead-letter exchange. `worker-default` consumes it together with
`default`.

- Beat tasks that the next run replaces go there, with `expires` equal to their period and no retries: the two
  above, and later `relay_outbox` and `draw_due_queues`. A failed run is logged as `task.failed` and its
  message is dropped.
- A Beat task whose run matters (`daily_sales_report`, which has retries) stays on `default`.

RabbitMQ drops expired messages **only at the head of a queue**, so a message of 300 s keeps the expired ones of
60 s behind it. One hour without a worker, with times scaled 100 times: at most 8 messages waited, and 38 to 39
with `relay_outbox` every 10 s added. A consumer that arrived late received 0 to 4 of them, because
RabbitMQ drops the expired ones when they reach the head; the worker's own check of the header is a
second barrier. A few dozen small messages do not justify a queue per period.

## Alternatives considered

- **Stay on `default` and strip the AMQP `expiration`:** nothing reaches `dead_letter`, but the whole pile waits until a
  worker discards it.
- **Accept the dead letters:** hides the failures that `dead_letter` exists to show.
- **One queue per period:** no message waits behind a longer one, for one more queue and consumer per period.

## Consequences

- A queue with no consumer fails in silence: messages expire, nothing is logged and Beat stays healthy, because its
  check only proves that its scheduler runs. `tests/unit/test_compose_celery.py` checks that every queue
  used by a route or by Beat is in the `-Q` of some Compose worker. An alarm for the absence of successful runs is an
  open point of Day 10.
- It is a new queue, so no existing queue has to be replaced.
