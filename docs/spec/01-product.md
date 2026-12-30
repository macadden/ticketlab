# 01 · Product

TicketLab is an online box office for small and medium events (gigs, talks, meetups). Organisers
publish events with ticket types and capacity; buyers search, reserve tickets for 10 minutes,
pay through a simulated gateway and receive PDF tickets with signed QR codes; door staff validate
the QR codes from a phone browser.

Purpose: an academic portfolio project that demonstrates FastAPI, RabbitMQ and AWS. It runs locally
first (week 1) and is then wired to AWS Free plan services (week 2). No real payments, no custom
domain, no native mobile app: every screen is a responsive web page.

## Actors

| Actor | Description |
| --- | --- |
| Organizer | Creates, edits and publishes events; assigns door staff; sees sales |
| Buyer | Searches events, reserves, pays, downloads tickets |
| Door staff | Any user an organizer assigns to a specific event; validates its tickets |
| Fake payment gateway | External system simulated in-app; calls back through a signed webhook |
| Fake identity provider (iteration 2) | External system simulated in-app that verifies a buyer's national ID (DNI); calls back through a signed webhook |
| Clock | Celery Beat schedules |

Authorisation model:

- A person is identified by `users.id`; the identity provider's (`iss`, `sub`) only maps to it, and
  accounts are never linked by email (F0 in `04-flows.md`, S-28).
- Every authenticated user is a buyer (no group needed).
- `organizer` is the only Cognito group. It is granted by an administrator script, never at sign-up.
- Door staff is a per-event assignment stored in `event_staff` and DynamoDB `door_access`, not a role.

## Use cases

| ID | Actor | Use case | Technology exercised | Scope |
| --- | --- | --- | --- | --- |
| CU-01 | All | Sign up and sign in | Cognito, JWT, FastAPI dependencies | MVP |
| CU-02 | Organizer | Create an event with ticket types and capacity | FastAPI, PostgreSQL (RDS), Alembic | MVP |
| CU-03 | Organizer | Upload the event poster | S3 presigned POST, magic-byte validation, CloudFront | MVP |
| CU-04 | Organizer | Publish the event | Outbox + Celery → EventBridge → Lambda → OpenSearch | MVP |
| CU-05 | Buyer | Search events by text, city and date | OpenSearch, Redis catalogue cache | MVP |
| CU-06 | Buyer | Reserve tickets for 10 minutes | Redis (Lua stock counter), Celery, RabbitMQ wait queues | MVP |
| CU-07 | Gateway | Approve or reject a payment (webhook) | HMAC-signed webhook, idempotent Celery task | MVP |
| CU-08 | System | Issue PDF tickets with a signed QR | Celery `tickets` queue, S3, EdDSA JWT with key from Secrets Manager | MVP |
| CU-09 | Buyer | List and download my tickets | S3 presigned GET, RTK Query | MVP |
| CU-10 | Buyer | Receive notifications | EventBridge → SQS → Lambda → DynamoDB | MVP |
| CU-11 | Door staff | Validate a ticket at the door | CloudFront → API Gateway → Lambda → `door_access` check → DynamoDB conditional write | MVP |
| CU-15 | Organizer | Assign or remove door staff for an event | FastAPI, DynamoDB `door_access`, non-enumerating response | MVP |
| CU-12 | Organizer | Download a daily sales report (CSV) | Celery Beat, S3 | Iteration 2 |
| CU-13 | Buyer | Query the catalogue through GraphQL | Strawberry in FastAPI | Iteration 2 |
| CU-14 | Organizer | Automatic poster thumbnail | S3 event → Lambda (Pillow) | Iteration 2 |
| CU-16 | Organizer | Cancel a published event | Outbox, revocation in `checkins`, simulated refunds | Iteration 2 |
| CU-17 | Buyer | Join the virtual waiting room of a high-demand event: a lottery drawn at `on_sale_at` among those who joined before it | PostgreSQL `queue_entries` with a Redis sorted-set cache, Celery Beat draw, Turnstile, admission token, risk policy | Iteration 2 |
| CU-18 | Buyer | Verify my national ID (DNI), required to join a waiting room | Simulated provider behind a flag, HMAC-signed webhook, idempotent Celery task, keyed DNI hash | Iteration 2 |

## General use case: "Attend an event"

An organiser publishes an event; a buyer finds it, reserves two tickets, pays, receives the PDFs
with QR codes and a notification; on the day, the assigned door staff scan the QR and the system accepts it exactly
once. This path touches every piece of the stack and is the script for the demo and the end-to-end
test.

## Business rules

1. A reservation holds tickets for 10 minutes, or until the event starts if that is sooner. If
   unpaid, the tickets return to stock.
2. A buyer may hold at most 6 tickets per event across active reservations and confirmed purchases
   (counted per identity, rule 11). One reservation holds at most 6 units in total across its ticket types.
3. A QR code is valid once. A second scan answers "already checked in" with the time of the first.
4. A payment webhook may arrive duplicated or late. Duplicates never charge twice or issue twice;
   an approved payment for an expired reservation triggers a simulated refund and issues nothing.
5. Only `PUBLISHED` events that have not started appear in search. Ticket sales open at
   `on_sale_at` (or at publication when it is empty) and close when the event starts.
6. Prices are integer cents in ARS; tickets are general admission (no seat map).
7. An organiser may only manage their own events.
8. A buyer may have only one active `HELD` reservation per event.
9. Only staff assigned to an event may validate its tickets.
10. In the MVP a published event cannot be cancelled; CU-16 adds cancellation in iteration 2.
11. The limit of 6 tickets per event counts per identity (normalised email) and per payment method, not per account.
12. From iteration 2, events with `on_sale_at` use the waiting room by default (the organizer may turn
    it off). To join it, a buyer needs a DNI verified (CU-18) before the event's cutoff, `on_sale_at`
    minus `identity_lead_hours` (24 by default; the organizer may raise it), which the event page
    shows. Everyone who joins before `on_sale_at` gets a place by lottery drawn at `on_sale_at`;
    later arrivals queue behind them in arrival order. Only callers with a valid admission token can
    reserve a queued event. Account age plays no part.
13. Two abandoned reservations (expired, or cancelled by the buyer) in one event block that identity
    from reserving in that event for 30 minutes. Counting cancellations closes the "hold for 9 minutes,
    cancel, repeat" loophole.
14. Tickets are bound to the buyer's account (`holder_id`) and there is no transfer feature. The PDF
    prints the holder's email and, from iteration 2, the masked DNI (`**.***.123`) when the holder has
    verified it; checking a person's ID against it at the door is a venue procedure that the system
    does not automate (accepted risk in `11-security.md`). A verified DNI is bound to one account and
    never changes.
15. An approved payment that cannot be applied (reservation no longer `HELD` or expired, amount or
    currency mismatch, payment-method limit exceeded) is refunded (simulated), never kept. The first
    decision stored for a payment wins: a different one that arrives later, such as an approval after
    a rejection, is reported and changes nothing, so there is nothing to refund.
16. A published event's `starts_at` and `on_sale_at` cannot change in the MVP (issued QR codes embed
    the start time); title, description, city and venue can.

Bot defense and anti-scalping controls are in `12-bot-defense.md`.

Security requirements for every use case are in `11-security.md`.

## Out of scope

Native mobile apps, real payment providers, real identity verification (KYC) providers, correcting
a verified DNI, seat maps, refunds requested by buyers, email or SMS
delivery (notifications are an in-app inbox), custom domains, multi-tenancy.
