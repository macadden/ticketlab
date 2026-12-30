# 0020 · A task that kills its process is retried a bounded number of times

- Status: accepted
- Date: 2026-12-30

## Context

With `task_acks_late` and `task_reject_on_worker_lost`, RabbitMQ requeues the message of a task whose process dies. A
task that kills its process every time (memory exhausted while drawing a PDF) loops forever, never reaches `dead_letter` and logs
nothing.

Measured with a real prefork worker, one process, on the pinned versions (Celery 5.7.0, billiard 4.3.2, RabbitMQ 4.3.9):

| Option | Process killed (SIGKILL) | Whole container killed | Ends in | `task.failed` |
| --- | --- | --- | --- | --- |
| Before this ADR | 118 runs in 20 s, no end | not measured | never leaves the queue | none |
| **`task_retry_on_worker_lost`, 3 retries** | 4 runs | 6 kills, 6 runs, still queued: not counted | `dead_letter` | one |
| Quorum queues, delivery limit 3 | 4 runs | 4 runs | `dead_letter` | none |
| `task_reject_on_worker_lost=False` | 1 run | not measured | `dead_letter` | one |

A real out-of-memory kill in a container limited to 300 MB behaved like the first column: the kernel killed the
child, the container stayed up, and the second option ended in `dead_letter` after 4 runs.

## Decision

`task_retry_on_worker_lost=True` for every task. Celery sends the task again, counts it against `max_retries` and, when they run
out, rejects it without requeue and logs `task.failed`.

- Every task sets `default_retry_delay=4`. This retry uses that value, not the task's exponential backoff, and Celery's
  default is 180 s (measured), above the 16 s limit of ADR 0016. `test_long_waits.py` checks it for every
  task.
- Beat tasks on `periodic` have `max_retries=0`: one run, one `task.failed`, the message is dropped and the next
  run replaces it (measured in Day 4A: `periodic` and `dead_letter` both ended empty).
- Every worker container has a memory limit, locally and in `compose.aws.yml`, so that the kernel kills the child
  and not the instance.
- The logging of lost processes is fixed in the same change. `task.retry_scheduled` had no `task_name`, `task_id`, `queue`
  or `correlation_id`, and `task.failed` had no `correlation_id`, because the worker's main process writes them. A
  lost Beat task still has none: its message carries no id, and the one its run made died with the process.
- Two library lines are fixed too. Celery's second ERROR for the same loss is dropped, only when its exception is
  `WorkerLostError`. billiard's "Process ... exited with" went to stderr as plain text, outside the format and the
  redaction; it is now a WARNING in the log format, because it is the only line that has the signal.

## Alternatives considered

- **Keep the loop:** occupies a process forever and hides the failure.
- **Quorum queues with a delivery limit:** also count the loss of the container. But every queue has to be deleted and
  recreated, there is no `task.failed`, so the alarm stays silent, and Celery's native delayed delivery left the broker with 37
  queues where our topology declares 7. It does not fix the waits either (ADR 0016).
- **`task_reject_on_worker_lost=False`:** one accidental kill sends good work to `dead_letter`, and only the sweeps of ADR 0019
  would bring it back.

## Consequences

- A task that takes the whole container down every time is still redelivered without limit. Accepted risk; the memory
  limits make it unlikely.
- **Open until 4C: a task that raises Python's `MemoryError` is not limited either.** Measured on 2026-12-30 with a
  real worker, one process, and a task with 3 retries: its first run logs `task.failed` and then the whole worker stops
  with `Unrecoverable error: MemoryError` (CRITICAL). The message was never acknowledged, so it goes back to the queue
  uncounted, and it stopped the worker again after both restarts. It never reached `dead_letter`. This is an
  exception, not a killed process: Celery raises `MemoryError` again in the worker's main process, so neither
  `task_retry_on_worker_lost` nor a memory limit helps. Very unlikely in the tasks of 4A; plausible when drawing PDFs and
  images. Day 4C fixes it before its first PDF task (`09-roadmap.md`).
- If the retry cannot be published, Celery requeues the original without counting it. Read in
  `celery/worker/request.py` and tested by running that code with no broker listening; not reproduced against RabbitMQ.
- Under a memory alarm the publish does not fail: it waits, and the retry is counted when the alarm ends (measured,
  63 s). After an alarm of more than about 3 minutes RabbitMQ also redelivers the original, uncounted, so both can
  run (`05-async.md`). They are two separate chains, each limited by `max_retries`, so the runs are still bounded once
  the alarm ends (reasoned, not measured: the measurement ended before the second chain had run).
- Lost processes and exceptions share one `max_retries`.
- After `dead_letter`, payments and tickets come back through the sweeps of ADR 0019, and expiries through
  `sweep_expired_reservations`.
- Memory on the 2 GB instance: a one-process worker used 116 to 120 MiB idle. With `worker-payments` and `worker-tickets`
  the AWS set is about 860 MiB idle before the operating system, partly estimated. Day 9 measures it.
