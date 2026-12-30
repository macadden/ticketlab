# 0019 · A payment decision is stored before the webhook answers 202

- Status: accepted
- Date: 2026-12-30

## Context

F2 said that the webhook stores nothing, answers 202 and enqueues `process_payment` with the decision in its
arguments. After the 202 the provider never sends it again, so a refused publish, retries that run out or a lost
broker volume would lose a payment in silence. `generate_ticket_pdf` had the same gap: it is enqueued
after the payment commits, and nothing found a ticket left in `PENDING_PDF`.

Measured on the pinned versions (Celery and kombu 5.7.0, RabbitMQ 4.3.9): under a memory alarm a publish
failed after 4.0 s, and its message was still delivered later, twice. A failed publish is an unknown
outcome, never "not sent".

## Decision

**Store, commit, then 202.** After verifying the signature, the webhook writes the decision on the payment row:
`raw_payload` (only the five validated fields), `payment_fingerprint`, `decided_at` and `recover_at`, with
`WHERE provider_ref = :ref AND status = 'PENDING' AND raw_payload IS NULL`. It then enqueues
`process_payment(payment_id)`, which reads the decision from the row.

| Case | Webhook answer |
| --- | --- |
| Stored; enqueued, or the enqueue failed or is unknown | 202; the failure goes to `FailureLog` and the sweep sends it again |
| PostgreSQL fails, or the COMMIT is unknown | 503; the provider repeats it, and the store is idempotent |
| Same decision again | 202, nothing changes |
| A different decision | 202; **the first one stored wins**, the other is audited as `payment.decision_conflict` (WARNING) |
| Unknown `provider_ref` | 202 and `payment.unknown` |

**Two Beat sweeps** on `periodic`, every 60 s, find due rows (`recover_at <= now`): `PENDING` payments with a stored
decision, and `PENDING_PDF` tickets. Both rows get `recover_at = now + 60 s` when that work is created. `now` is the
application's clock, as in every service, not PostgreSQL's `now()`. Each run reads at most 100 ids, oldest first, ends its
transaction, publishes one by one and stops at the first failure of RabbitMQ or PostgreSQL.
Only the rows the broker confirmed, and that are still unfinished, move back:

    recover_at = now + least(60 s * 2^least(recovery_attempts, 6), 1 h)    -- the value before adding 1

The exponent is capped, not only the result: `60 s * 2^n` is out of range at n = 38 for a PostgreSQL
`interval` and at n = 41 for a Python `timedelta` (both checked), reached after about 33 hours of failures. The row
could then never be rescheduled. The sweeps never give up.

**Locks.** Checkout locks the reservation, then inserts or reads the payment, and never locks the payment row. The webhook
locks only the payment row. A stress test on PostgreSQL 16.16 (reserve, checkout, webhook, process, expire and cancel on
the same reservations) gave 0 deadlocks in two runs with 263 confirmations; `sold`, `held` and tickets
matched. With a checkout that also locked the payment row, it gave 116.

**Audit.** The line after COMMIT stays. The row is the durable record: `decided_at` says when the decision
arrived, `updated_at` when it was applied, and `refund_reason` why it was refunded. `updated_at` means that only once the
payment is final: until then, storing the decision and each move of the sweep change it too. `audited_change` accepts several events
for one transaction, `change.stores(first, *others)`. After an unknown COMMIT it records one `commit.outcome_unknown`, for the
first success event, and the failure findings (`payment.mismatch`, `payment.limit_exceeded`) as they are: they describe
what arrived, not what was stored.

## Alternatives considered

- **A sweep of `PENDING` payments alone:** the row does not say what the provider decided.
- **Provider retries alone** (503 when the enqueue fails): covers the publish, but nothing that fails after the 202.
- **Processing inside the request:** safe, but drops the `payments` queue, which this project exists to practise.
- **A `payment_webhooks` table:** also keeps conflicting decisions and unknown references, for one more table, its grants
  and a retention rule. The audit log is enough for those two.
- **Giving up after N attempts:** abandons a paid order until someone notices.
- **An append-only audit table:** proves that nobody edited a record, but repeats the rows and has no reader here.
- **`decided_at` as the time that makes an approval late:** helps only between `expires_at` and the expiry task;
  after that the units are gone.

## Consequences

- A lost message costs about 2 minutes with a healthy broker and worker. Duplicates are more likely, so every step stays
  idempotent: `generate_ticket_pdf` ends with an `UPDATE ... WHERE status = 'PENDING_PDF'` and writes `TicketIssued` only if
  it changed a row.
- An approval that arrives after a stored rejection is reported, not refunded: business rule 15 changes.
- Lateness is judged when `process_payment` runs. If RabbitMQ is down past the hold, a buyer who paid in time is refunded.
- Work that always fails returns every hour: 24 `task.failed` lines and 24 messages in `dead_letter` a day for each item. Day 9
  sets the limit of that queue.
- Not recorded: the correlation id of a rejected payment, the attempt number, and proof that nobody edited the row.
  Refusals without a transaction (bad signature, unknown reference) exist only in the log.
- The identity webhook of iteration 2 (F9) copies the old rule, with the same loss. Open point for CU-18.
