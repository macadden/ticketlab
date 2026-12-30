# 03 · Domain model

Ten PostgreSQL tables in the MVP (twelve from iteration 2, which adds `identity_verifications` and
`queue_entries`) and four DynamoDB tables. PostgreSQL stores everything involving money or
capacity; DynamoDB stores high-write, key-accessed data.

## Class diagram

```mermaid
classDiagram
  class User {
    uuid id  "new_id()"
    str auth_issuer
    str auth_subject
    str email
    str identity_hash
    datetime created_at
    str dni_hash "iteration 2"
    str dni_suffix "iteration 2"
    datetime identity_verified_at "iteration 2"
  }
  class Event {
    uuid id
    uuid organizer_id
    str title
    str description
    str city
    str venue
    datetime starts_at
    EventStatus status
    str poster_key
    int version
  }
  class TicketType {
    uuid id
    uuid event_id
    str name
    int price_cents
    int capacity
    int sold
    int held
  }
  class Reservation {
    uuid id
    uuid buyer_id
    uuid event_id
    ReservationStatus status
    datetime expires_at
    int total_cents
    str idempotency_key
    str idempotency_fingerprint
    confirm()
    expire()
    cancel()
  }
  class ReservationItem {
    uuid reservation_id
    uuid ticket_type_id
    int quantity
    int unit_price_cents
  }
  class Payment {
    uuid id
    uuid reservation_id
    uuid provider_ref
    PaymentStatus status
    int amount_cents
    str currency
    RefundReason refund_reason
  }
  class Ticket {
    uuid id
    uuid reservation_id
    uuid ticket_type_id
    uuid holder_id
    uuid jti
    str pdf_key
    TicketStatus status
  }
  User "1" --> "*" Event : organizes
  Event "1" --> "*" TicketType
  User "1" --> "*" Reservation : buys
  Reservation "1" --> "*" ReservationItem
  ReservationItem "*" --> "1" TicketType
  Reservation "1" --> "*" Payment
  Reservation "1" --> "*" Ticket
  Ticket "*" --> "1" TicketType
  class EventStaff {
    uuid event_id
    str email_normalized
    uuid staff_id
  }
  Event "1" --> "*" EventStaff : door staff
  class IdentityVerification {
    uuid id
    uuid user_id
    VerificationStatus status
    str provider_ref
    str dni_hash
  }
  class QueueEntry {
    uuid event_id
    str identity_hash
    datetime joined_at
    int position
  }
  User "1" --> "*" IdentityVerification : iteration 2
  Event "1" --> "*" QueueEntry : iteration 2
```

## PostgreSQL tables

All primary keys, `users.id` included, are UUIDv7 generated in the application by `app.domain.ids.new_id()` (standard library `uuid.uuid7()`, Python 3.14), stored as PostgreSQL `uuid` without a server default. IDs are not secrets: UUIDv7 embeds its creation time, so authorisation never relies on an ID being hard to guess. All timestamps are `timestamptz`; `created_at`, `updated_at` and `processed_at` default to `now()`.

Lengths and defaults the table below does not repeat: hashes and fingerprints are at most 64 characters, `status` 16, `outbox_events.type` 64, `processed_tasks.task_key` 255, `event_staff.email_normalized` 254; `events.status` defaults to `DRAFT` and `outbox_events.attempts` to 0. Unique constraints that repositories map to domain errors (`15-errors.md`) have fixed names, pinned by `tests/unit/test_model_constraints.py`.

Identity provider identifiers never become keys (ADR 0010). The session token's `iss` and `sub` are stored as text in `users.auth_issuer` and `users.auth_subject` and only resolve the caller to `users.id` (`06-api.md`, F0 in `04-flows.md`). OpenID Connect defines `sub` as unique and never reassigned within its issuer, so only the pair identifies a person. Cognito's `sub` has a Cognito-specific format that may not be a valid RFC 9562 UUID and changes if users are ever migrated to another user pool; keeping it out of keys and foreign keys isolates the data model from both.

| Table | Columns | Constraints and indexes |
| --- | --- | --- |
| `users` | `id`, `auth_issuer` (≤ 255), `auth_subject` (≤ 255), `email` (≤ 254, lower-cased and NFC), `identity_hash`, `created_at`, `updated_at` | Unique (`auth_issuer`, `auth_subject`): both stored exactly as received (case-sensitive text), never parsed as UUIDs, never used as foreign keys and never logged in clear (S-28); `email` unique; `identity_hash` = HMAC of the canonical email (S-22), unique together with `auth_issuer` (`uq_users_issuer_identity`: a second account of the same person gets 403 `identity_conflict`, S-22), fixed at provisioning; index (`identity_hash`) for the purchase limit, which looks an identity up whatever its issuer (F1 step 7.3); `created_at` is informational only: the waiting room measures the identity cutoff from `identity_verified_at`, never from `created_at` (ADR 0014). Iteration 2 adds `dni_hash` (null, unique `uq_users_dni_hash`; HMAC of the normalised DNI with `dni_pepper`, S-29), `dni_suffix` (char 3, null; last 3 digits, printed masked on tickets) and `identity_verified_at` (null), all three set together by an approved verification and never changed afterwards; `CHECK` that the three are all null or all set. The DNI itself is never stored. Provisioned on the first authenticated request from the token's `email` claim (F0); `email` and `identity_hash` never change afterwards; roles come from the token, not the table |
| `events` | `id`, `organizer_id` → users, `title` (≤ 120), `description` (≤ 4000), `city` (≤ 80), `venue` (≤ 120), `starts_at`, `status`, `poster_key` null, `version` int default 1, `on_sale_at` null, `queue_enabled` bool default false, `admission_rate_per_min` default 60, `prequeue_minutes` default 30, `created_at`, `updated_at`; iteration 2 adds `queue_drawn_at` null and `identity_lead_hours` int default 24 | `status` in (`DRAFT`, `PUBLISHED`, `CANCELLED`); index (`status`, `starts_at`); index (`organizer_id`); `CHECK (on_sale_at IS NULL OR on_sale_at < starts_at)`; `version` increments on every change (edit, poster, publish) and orders search indexing; `starts_at` and `on_sale_at` are immutable once `PUBLISHED` (QR tokens embed the start time); `on_sale_at` null means on sale from publication. `on_sale_at`, `queue_enabled`, `admission_rate_per_min` and `prequeue_minutes` exist from the first migration (Day 2) and stay at their defaults in the MVP; `queue_drawn_at` and `identity_lead_hours` arrive with an iteration 2 migration, together with `CHECK (identity_lead_hours >= 0)` and `CHECK (NOT queue_enabled OR on_sale_at IS NOT NULL)`. `queue_drawn_at` is written only by the draw (F8, S-30); `identity_lead_hours`, like `on_sale_at`, is immutable once `PUBLISHED`; the identity cutoff is `on_sale_at - identity_lead_hours` (S-21) |
| `ticket_types` | `id`, `event_id` → events, `name` (≤ 80), `price_cents`, `capacity`, `sold` default 0, `held` default 0 | `CHECK (price_cents BETWEEN 0 AND 100000000)`, `CHECK (capacity BETWEEN 1 AND 10000)`, `CHECK (sold >= 0 AND held >= 0 AND sold + held <= capacity)`; index (`event_id`); at most 10 ticket types per event (service rule); created and deleted only while the event is `DRAFT`. Creating or deleting a ticket type and publishing lock the same `events` row (`FOR UPDATE`), so the status check and the limit of 10 hold under concurrency; deletion is a hard delete (S-11), and the foreign keys, which never cascade, refuse it once a reservation references the row |
| `reservations` | `id`, `buyer_id`, `event_id`, `status`, `expires_at`, `total_cents`, `idempotency_key` (≤ 64 chars), `idempotency_fingerprint` (char 64), `created_at`, `updated_at`; iteration 2 adds `admission_jti` uuid null | `status` in (`HELD`, `CONFIRMED`, `EXPIRED`, `CANCELLED`); `expires_at = min(created_at + 10 min, events.starts_at)`; unique (`buyer_id`, `idempotency_key`); `idempotency_fingerprint` = hex SHA-256 of the canonical request (`event_id` plus items sorted by `ticket_type_id`, compact JSON), never sent to clients; partial unique (`buyer_id`, `event_id`) `WHERE status = 'HELD'`; index (`status`, `expires_at`); index (`event_id`); `admission_jti` (iteration 2 migration) is the `jti` of the admission token the reservation consumed, never returned by the API, with partial unique `uq_reservations_admission_jti` `WHERE admission_jti IS NOT NULL`: each token is used by one reservation at most, also after a Redis restart (S-21) |
| `reservation_items` | `reservation_id`, `ticket_type_id`, `quantity`, `unit_price_cents` | PK (`reservation_id`, `ticket_type_id`); `CHECK (quantity BETWEEN 1 AND 6)`; the sum of quantities per reservation is at most 6 (service rule, F1) |
| `payments` | `id`, `reservation_id`, `provider_ref`, `status`, `amount_cents`, `currency`, `payment_fingerprint` null, `raw_payload` jsonb null, `decided_at` null, `refund_reason` null (≤ 32), `recover_at` null, `recovery_attempts` default 0, `created_at`, `updated_at` | `provider_ref` unique (generated by `new_id()` at checkout); `status` in (`PENDING`, `APPROVED`, `REJECTED`, `REFUNDED`); `CHECK (currency = 'ARS')`; partial unique (`reservation_id`) `WHERE status = 'PENDING'` (`uq_payments_reservation_pending`: checkout is idempotent, F2); `raw_payload` (only the five validated fields), `payment_fingerprint`, `decided_at` and `recover_at` are written together, once, when the webhook stores the decision (ADR 0019); `CHECK (num_nulls(raw_payload, decided_at, payment_fingerprint) IN (0, 3))`: the whole decision or none of it; `CHECK (status = 'PENDING' OR raw_payload IS NOT NULL)`: a finished payment keeps its decision; `CHECK (status <> 'PENDING' OR raw_payload IS NULL OR recover_at IS NOT NULL)`: a decision not applied yet can always be found by its sweep; `raw_payload` never returned by the API; `refund_reason` in (`amount_mismatch`, `currency_mismatch`, `reservation_not_held`, `reservation_expired`, `limit_exceeded`), written by `process_payment`, with `CHECK ((status = 'REFUNDED') = (refund_reason IS NOT NULL))`; `recover_at` and `recovery_attempts` belong to the sweep of unapplied decisions, with a partial index on `recover_at` `WHERE status = 'PENDING'`; index (`payment_fingerprint`) for the per-payment-method limit |
| `tickets` | `id`, `reservation_id`, `ticket_type_id`, `holder_id`, `jti`, `pdf_key` null, `status`, `issued_at` null, `recover_at` null, `recovery_attempts` default 0 | `jti` unique and never returned by the API; index (`holder_id`); `status` in (`PENDING_PDF`, `ISSUED`, `VOID`); `VOID` is used only from iteration 2 (CU-16); `recover_at` (60 s after the ticket is created) and `recovery_attempts` belong to the sweep of tickets without a PDF, with `CHECK (status <> 'PENDING_PDF' OR recover_at IS NOT NULL)` and a partial index on `recover_at` `WHERE status = 'PENDING_PDF'` (ADR 0019) |
| `event_staff` | `event_id` → events, `email_normalized`, `staff_id` null → users, `granted_by`, `created_at`, `synced_at` null | PK (`event_id`, `email_normalized`); index (`email_normalized`) for the lookups by email alone (F0 step 5, F6 step 4); email lower-cased and NFC-normalised; `staff_id` filled when the user exists or first signs in; `synced_at` set once the `door_access` item is written (a row with `staff_id` and no `synced_at` is retried, F6); at most 20 rows per event |
| `outbox_events` | `id`, `type`, `payload` jsonb, `correlation_id` uuid null, `created_at`, `published_at` null, `attempts` | Partial index on `created_at` where `published_at IS NULL` |
| `processed_tasks` | `task_key` PK, `processed_at` | Idempotency ledger for Celery tasks |
| `identity_verifications` (iteration 2) | `id`, `user_id` → users, `status`, `reason` null, `provider_ref`, `dni_hash`, `dni_suffix`, `created_at`, `decided_at` null | `status` in (`PENDING`, `APPROVED`, `REJECTED`), terminal once decided; `reason` is an internal code (`mismatch`, `unreadable`, `dni_already_bound`), never returned by the API; `provider_ref` unique (generated by `new_id()` when the verification starts); partial unique (`user_id`) `WHERE status = 'PENDING'` (`uq_identity_verifications_user_pending`: one verification in progress per user, F9); `dni_hash` and `dni_suffix` keep what the user submitted until the decision, because the DNI itself is never stored (S-29) |
| `queue_entries` (iteration 2) | `event_id` → events, `identity_hash`, `joined_at`, `position` int null, `admission_jti` uuid null, `admission_issued_at` null | PK (`event_id`, `identity_hash`): one entry per identity and event; source of truth of the waiting room (S-21, S-30), the Redis sorted set is a cache rebuilt from it (F8); `joined_at` from the database clock (`clock_timestamp()`) under the waiting-room advisory lock; `position` 0..n-1 written once by the draw for entries with `joined_at < on_sale_at`, null for late entries, which rank by `joined_at` behind every drawn one; partial unique (`event_id`, `position`) `WHERE position IS NOT NULL`; `CHECK (position >= 0)`; `admission_jti` and `admission_issued_at` are set together, once, by the token issue (`UPDATE ... WHERE admission_jti IS NULL`, F8 step 7), never returned by the API, and both null or both set (`CHECK`); a rejoin, allowed only when the token expired and no reservation carries its `jti`, sets `position = NULL`, a new `joined_at` and both admission columns to null in one transaction (no `DELETE`, so S-11 grants are unchanged) |

## Reservation state machine

```mermaid
stateDiagram-v2
  [*] --> HELD : reserve
  HELD --> CONFIRMED : payment approved before expires_at
  HELD --> EXPIRED : expire_reservation task
  HELD --> CANCELLED : buyer cancels
  CONFIRMED --> [*]
  EXPIRED --> [*]
  CANCELLED --> [*]
```

No transition leaves `CONFIRMED`, `EXPIRED` or `CANCELLED`. Any attempt raises
`InvalidReservationTransition`. An approved payment that cannot be applied (reservation not `HELD`
or expired, amount or currency mismatch, payment-method limit) becomes `REFUNDED` and emits
`PaymentRefunded`; the reservation is not touched.

Payment states: `PENDING → APPROVED | REJECTED | REFUNDED`, all terminal. A `PENDING` payment whose
webhook never arrives stays `PENDING` and blocks nothing: while the reservation is `HELD` and not
expired, a new checkout returns that same payment, and afterwards every checkout is refused.

## Domain events (outbox `type` values)

| Event | Emitted when | Payload |
| --- | --- | --- |
| `EventPublished` | Organizer publishes | `event_id`, `version` + search document (`title`, `description`, `city`, `venue`, `starts_at`, `status`, `poster_key`, `min_price_cents`) |
| `EventUpdated` | Published event edited | Same as `EventPublished` |
| `ReservationExpired` | Timer expires a `HELD` reservation | `reservation_id`, `buyer_id` |
| `ReservationConfirmed` | Payment approved in time | `reservation_id`, `buyer_id`, `ticket_ids` |
| `TicketIssued` | PDF uploaded | `ticket_id`, `holder_id`, `event_id` |
| `PaymentRefunded` | Approved payment that cannot be applied (late, mismatch, limit) | `payment_id`, `reservation_id`, `buyer_id` |
| `EventCancelled` (iteration 2) | Organizer cancels (CU-16) | `event_id`, `ticket_ids` |

EventBridge envelope: `Source = "ticketlab.core"`, `DetailType = <event type>`,
`Detail = {"id": <outbox id>, "occurred_at": ..., "correlation_id": <uuid or null>, "data": <payload>}`. Consumers deduplicate by `id`.

## DynamoDB tables

Provisioned mode. The account's always-free allowance is a total of 25 RCU and 25 WCU across all
tables and GSIs in the region (verify on the DynamoDB pricing page before Day 9), so capacity is
budgeted: `checkins` 5/5 plus its GSI 2/2, `notifications` 5/5, `door_access` 2/2, `identities` 1/1
(15 RCU / 15 WCU in total). A new table or GSI must keep the total at 25 or less.

| Table | Keys | Attributes | Access pattern |
| --- | --- | --- | --- |
| `checkins` | PK `ticket_id` (S) | `event_id`, `scanned_at`, `staff_id` (`users.id`, copied from the `door_access` item), `gate`, `status` (`CHECKED_IN`; `REVOKED` from iteration 2) | `PutItem` with `attribute_not_exists(ticket_id)`; GSI `event_id-index` (PK `event_id`, SK `scanned_at`) to count entries. A `REVOKED` item makes every later scan fail |
| `door_access` | PK `event_id` (S), SK `staff_subject` (S) | `staff_id` (`users.id`), `granted_by` (`users.id` of the organizer), `granted_at` | The sort key is the staff member's `users.auth_subject`, because the `checkin` Lambda only knows the token's `sub` and never reads PostgreSQL; `staff_id` lets it log and store the internal id. Written and deleted by the API (CU-15); `GetItem` by the `checkin` Lambda before validating any ticket. Items are per environment: the issuer is fixed by the authorizer in AWS and by `DevTokenVerifier` locally |
| `identities` | PK `identity_hash` (S) | `created_at` | Written only for verified emails: conditional `PutItem` (`attribute_not_exists`) by the `post_confirmation` Lambda. `pre_signup` only reads it (`GetItem`) and rejects the sign-up when the identity already exists. Writing at confirmation, not at sign-up, means nobody can block someone else's email by signing up with it and never verifying it (S-22) |
| `notifications` | PK `user_id` (S, `users.id`), SK `sk` = `<occurred_at ISO>#<outbox event id>` | `type`, `title`, `body`, `read` (bool), `ttl` (epoch, 30 days) | Query by user, `ScanIndexForward=false`, limit 20; `PutItem` with `attribute_not_exists(sk)` so a redelivered event creates no duplicate; marking read is `UpdateItem` with `ConditionExpression="attribute_exists(sk)"` on the caller's own key, so an unknown `sk` answers 404 instead of creating an item; TTL enabled on `ttl`. `title` and `body` are fixed Spanish templates per event type and never contain user-written text |
