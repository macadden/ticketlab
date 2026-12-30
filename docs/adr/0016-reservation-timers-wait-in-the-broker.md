# 0016 · Reservation timers wait in RabbitMQ, not in the worker

- Status: accepted
- Date: 2026-12-28

## Context

`expire_reservation` was sent with a Celery countdown of up to 10 minutes. A worker receives such a
message at once and keeps it, unacknowledged, until it is due. For that to work Celery raises the
consumer's prefetch count by one for each waiting message, which needs global QoS. RabbitMQ 4 denies
it by default (deprecated feature `global_qos`), and kombu no longer asks for it on RabbitMQ 4, so
the limit stays at the worker's concurrency (`worker_prefetch_multiplier=1`).

Measured on the pinned versions (Celery and kombu 5.7.0, RabbitMQ 4.3.9), one worker process: one
waiting 10-minute message is enough, and an immediate task had not run after 25 s. With `-c 4`, four
open reservations would stop every task of the `default` queue, expiries included.

## Decision

Two wait queues that no worker consumes. RabbitMQ keeps the message until the queue's TTL ends and
then dead-letters it to `default`.

| Queue | `x-message-ttl` | Takes a delay of |
| --- | --- | --- |
| `expiry_wait` | the full hold (`HOLD_DURATION`) plus 1 s: 601 s | more than 570 s |
| `expiry_tick` | 30 s | more than 0 and up to 570 s |
| `default` (no wait) | none | 0 or less: already due |

- RabbitMQ removes expired messages only from the head of a queue. With one TTL per queue the first
  in is always the first out, so no message waits behind a longer one. The TTL is a queue argument,
  never a per-message `expiration` ([TTL](https://www.rabbitmq.com/docs/ttl), read 2026-12-28).
- A message sent to a wait queue, or to `default` with no delay, carries no countdown or ETA. With one
  it would leave the wait queue and then sit in the worker for the rest of the hold: the original
  problem.
- A hold ends early only because its event starts. Its message goes through `expiry_tick`; the task
  finds the hold not yet due and dispatches it again with the remaining time, as it already did for
  any early message, until it is due: at most 19 rounds. The extra second in `expiry_wait` keeps a
  full hold from arriving early.
- The adapter chooses the queue from the delay. The `TaskDispatcher` port does not change.
- A delay of 0 or less goes straight to `default`: the sweep sends holds that are already overdue.
- Both queues dead-letter through the default exchange (`x-dead-letter-exchange=""`) with
  `x-dead-letter-routing-key=default`. Without the key the message would keep `expiry_tick` as its
  routing key and return to the same queue, which RabbitMQ detects as a cycle and drops. The
  default exchange needs no binding that could be missing, and a retry of the task goes to
  `default`, not back to a wait queue.
- The dispatcher declares the wait queue and `default`, once per connection; every worker declares
  all the queues each time it connects.
- The wait queues are not in Celery's `task_queues`: a worker started without `-Q` consumes every
  queue in it and would run the timers at once.
- No message on a work queue carries a countdown or ETA above 16 s (`05-async.md`). Each one holds a
  prefetch slot while it waits, and a worker has only as many slots as processes. 16 s is the longest
  wait the specs need: the fifth exponential retry of `process_identity_result` (iteration 2). Until
  2026-12-30 `process_payment` had five as well; it now has three (see Consequences). It limits every task's
  retry policy: Celery's defaults are 600 s for `retry_backoff_max` and 180 s for a retry without
  backoff (`default_retry_delay`). Longer waits use a wait queue. A test computes the longest wait of
  every registered task and checks what the dispatcher publishes.

How late a reservation expires, with a healthy broker and worker: about 1 s for a full hold; up to
about 31 s for one that ends when its event starts, whose tickets nobody can buy any more.

**Lost messages.** Three ways to lose a timer, none of which reaches the buyer as an error:

- RabbitMQ dead-letters from classic queues without publisher confirms, which its documentation calls
  [not safe](https://www.rabbitmq.com/docs/dlx#safety). A crash at that moment loses the message.
  The producer's own confirm only covers the way into the wait queue.
- The message expires while `default` does not exist, for example during "Replacing a queue"
  (`infra/README.md`). `mandatory=True` only reveals that the wait queue is missing.
- The task runs out of retries: three, within about 7 s. A PostgreSQL outage longer than that sends
  the timers that arrive during it to `dead_letter`, and a short hold is exposed on every round.

The recovery is `sweep_expired_reservations` (every 60 s), which reads PostgreSQL and needs no message. It
picks up holds more than 60 s overdue, so a lost timer costs at most about 120 s with a healthy broker and
worker, plus one minute for every 500 overdue holds.

## Alternatives considered

- One wait queue with a per-message TTL: a short timer waits behind long ones, up to 10 minutes.
- A larger prefetch: measured, a multiplier of 500 works with 30 timers and blocks with 600. It only
  moves the limit, and one worker process would hoard every message.
- Allowing `global_qos` in RabbitMQ: measured, no effect, because kombu does not request it on
  RabbitMQ 4.
- Quorum queues with Celery's native delayed delivery (corrected 2026-12-30; first written as not tested):
  it does not work with our topology. Native delayed delivery does not support `direct` exchanges, which
  all our queues use, and a 5 s countdown still blocked an immediate task for 5 s. It also means
  deleting and recreating every queue, and the broker ended with 37 queues where we declare 7 (ADR 0020).
- Only the sweep: every expiry would be up to 120 s late, and the common case would depend on polling.
- Closing sales 10 minutes before the start, so that every hold is a full one: loses last-minute
  sales, when people buy at the door.

## Consequences

- The number of open reservations no longer affects the workers, and waiting messages are not
  subject to RabbitMQ's 30-minute acknowledgement timeout.
- A short hold costs one publish and one short transaction every 30 s, and one `task.noop` line.
- The 16 s limit bounds the blocking of a work queue; it does not remove it. Settled on 2026-12-30 for
  Day 4, with one `payments` process and two `default` ones in AWS. Measured, the longest that other work waited:

  | Case | Wait |
  | --- | --- |
  | One `payments` process, one payment failing with 5 retries (1, 2, 4, 8, 16 s) | 15.4 s |
  | The same with 3 retries (1, 2, 4 s) | 3.4 s |
  | Two `default` processes, two countdowns of 5 s | 5.0 s, expiries included |

  So `process_payment` has 3 retries, and its sweep covers longer failures (ADR 0019);
  `generate_ticket_pdf` has 3 (1, 2, 4 s), accepted; and `send_fake_webhook` waits in a third wait queue, `webhook_wait`,
  with a TTL of 3 s that dead-letters to `default`, instead of a random countdown of 2 to 5 s.
  More processes would cost memory and only move the limit.
- Under a RabbitMQ memory alarm (36 s, one `payments` process) the whole worker stopped, even for tasks that
  publish nothing; afterwards everything ran and nothing was lost.
- An unknown publish outcome, a retry after one, or a worker lost between dispatching again and
  acknowledging can leave several messages for one hold. All end at its expiry; the task is
  idempotent.
- Changing `HOLD_DURATION` or a TTL changes queue arguments: the queue must be replaced, which loses
  its timers (`infra/README.md`).
- Tests shorten a TTL with a RabbitMQ policy on their own broker (the lower of policy and argument
  applies), so there is no setting for it. The real arguments are asserted separately, because a
  policy would hide a wrong one.
- The sweep's margin is 60 s (2026-12-29; first written as 30 s). It has to be longer than the 31 s above, or
  it would pick up ticks that are only on their way, and `reservation.sweep_enqueued` would stop meaning
  "messages are being lost".
- The queues stay classic (ADR 0020). This ADR first said that quorum queues would move every countdown to
  native delayed delivery and leave the 16 s limit without a reason. That was wrong: the limit holds for
  either queue type.
