# 04 · Flows

Ten flows (F0 to F9) cover the general use case and iteration 2's waiting room and identity check. F0 resolves who is calling; F1 and F2 are the technical core: concurrency, the timer
and idempotency. Security controls are referenced by their IDs in `11-security.md`.

## Happy path: reserve → pay → issue

```mermaid
sequenceDiagram
  participant G as Fake gateway
  participant F as Front
  participant A as FastAPI
  participant R as Redis
  participant P as PostgreSQL
  participant C as Celery
  F->>A: POST /api/v1/reservations (Idempotency-Key)
  A->>R: Lua: reserve stock (fast filter)
  R-->>A: OK
  A->>P: UPDATE ticket_types SET held = held + q WHERE fits; INSERT reservation HELD
  A->>C: expire_reservation, waits in RabbitMQ until expires_at
  A-->>F: 201 + expires_at
  F->>A: POST /reservations/{id}/checkout
  A-->>F: redirect URL
  F->>G: approve payment
  G->>A: POST /webhooks/payments (timestamp + HMAC)
  A->>P: store the decision, COMMIT
  A->>C: process_payment(payment_id)
  A-->>G: 202
  C->>P: verify amount; CONFIRMED; held -= q, sold += q; tickets; outbox
  C->>C: generate_ticket_pdf → S3
  Note over C: expire_reservation arrives later:<br/>status is not HELD, no-op
```

## F0 · Sign-in and caller resolution (CU-01)

Every authenticated request, local or AWS, follows the same steps; only the token issuer changes.

1. Sign-in. AWS: Cognito Managed Login, Authorization Code + PKCE, app client scopes `openid email`
   only. Cognito runs `pre_signup` on sign-up (S-22) and `pre_token` on every token issue and refresh,
   which adds `email` and `email_verified` to the access token (Cognito access tokens do not carry the
   email by default). Local: `/dev-login` calls `POST /api/v1/auth/dev-token`, which issues an HS256
   token with the same claim names, `iss = "urn:ticketlab:dev"` and `sub = dev_subject(email)`
   (`06-api.md`).
2. The front keeps the tokens in memory and sends the access token as `Authorization: Bearer` on
   `/api/v1/*` and `/checkin` (same origin; CloudFront → API Gateway in AWS, the Vite proxy locally).
3. `get_current_user` verifies the token through `TokenVerifier` and receives a `Principal`
   (`issuer`, `subject`, `email`, `email_verified`, `groups`). A token without `email` or with
   `email_verified` other than true is rejected as 401 `unauthenticated` (`auth.token_rejected`,
   reason `email_claim`).
4. Resolution: `SELECT id FROM users WHERE auth_issuer = :iss AND auth_subject = :sub`. Found → that
   `users.id` is the caller for the rest of the request, and `actor_id` is bound to it in the logs.
5. Provisioning when not found: normalise the email (trim, lower-case, NFC), compute `identity_hash`
   from the S-22 canonical form and `INSERT ... ON CONFLICT DO NOTHING RETURNING id`, without a
   conflict target, so a clash on any of the three unique constraints of `users` inserts nothing and
   never aborts the transaction. A row returned: the caller is new. No row: select again by
   (`auth_issuer`, `auth_subject`); found means a concurrent first request of the same caller won
   (both end with one row), not found means step 6. For a new caller, pending `event_staff` rows for
   that email get their `staff_id`, and the matching `door_access` items are written (F6; from
   Day 5, until then `synced_at` stays null). Audit `user.provisioned`, only when the insert returned
   a row; after an unknown COMMIT, `commit.outcome_unknown` instead, with the same `users.id` (which
   may not exist) and `subject_hash`.
6. Email or identity already linked to another (`iss`, `sub`): the insert returned nothing
   because of `uq_users_email` or `uq_users_issuer_identity`, and the select finds no row either (for example a Cognito user deleted and created again, or
   `a.na+2@gmail.com` after `ana@gmail.com`). Never link accounts by email: answer 403
   `identity_conflict`, audit `user.identity_conflict`; an administrator resolves it by hand (S-28,
   S-22). This is the final barrier against duplicate identities; Cognito's `pre_signup` is the early
   filter, and locally it is the only one, so the Cloned accounts scenario runs in CI.
7. Token email different from the stored one for a known (`iss`, `sub`): keep the stored `email` and
   `identity_hash` (purchase limits must not move with an email change), log `user.email_mismatch`
   and continue. With the app client limited to `openid email`, users cannot change their email
   through the Cognito API, so this only happens after an administrator change.
8. Roles come from the token's `cognito:groups` on every request; the table never stores them.
   `GET /api/v1/me` returns `{id, email, roles}` for the caller only; the front uses that `id`, never
   the token's `sub`.
9. Logout. AWS: `POST /oauth2/revoke` with the refresh token and the app client id (revokes the
   refresh token and the access tokens issued from it), then redirect to the Managed Login `/logout`
   endpoint with `client_id` and `logout_uri`. Local: drop the dev token from memory. Access tokens
   are verified locally by the API, so one that was revoked still passes until it expires (15 minutes;
   accepted risk in `11-security.md`).

## F1 · Reserve (CU-06)

1. `POST /api/v1/reservations`, authenticated. GCRA rate limits in Redis: 5 per minute per identity and
   20 per minute per client IP, as independent buckets (S-05).
2. Request shape: `event_id`, 1 to 6 `items: [{ticket_type_id, quantity}]` with distinct
   `ticket_type_id`s, each quantity 1 to 6 and a total of at most 6 (422 `validation_error`), and the
   `Idempotency-Key` header: missing, 400 `idempotency_key_required`; not 1–64 characters from
   `[A-Za-z0-9_-]`, 422 `validation_error`.
3. Idempotency, then the anti-bot chain. The API computes `idempotency_fingerprint` (SHA-256 of
   `event_id` and the items sorted by `ticket_type_id`). If (`buyer_id`, key) already exists with the
   same fingerprint, return that reservation with 200 (`reservation.replayed`), whatever its status and
   without enqueueing anything; with a different fingerprint, answer 422 `idempotency_key_reused`
   (`idempotency.key_reused`).
   Anti-bot (`12-bot-defense.md`): MVP checks that no abandonment penalty is active (S-23): 429
   `reservation_cooldown`. The check comes after the lookup, so a replay is never blocked; if Redis
   does not answer it, 503 and nothing is reserved (S-27).
   Iteration 2 adds, for queued events only, a DNI verified before the event's cutoff (403
   `identity_verification_required` or `identity_verified_too_late`, S-29) and a valid single-use
   `X-Admission-Token` (S-21), plus the `RiskPolicy` score, which may require `X-Human-Token` (S-24, S-25).
   `AdmissionGuard` checks the token's signature, `typ`, `sub` (the caller's `users.id`), `evt` and
   `exp`, that its `jti` equals the caller's `queue_entries.admission_jti`, and that no reservation
   already carries that `jti`, so a replay is refused before it touches stock (403
   `admission_required`).
4. Every ticket type belongs to the event (422 `unknown_ticket_type`). An unknown event and a `DRAFT`
   one get this same answer, body included: a buyer must not learn that a draft exists. Items are
   processed sorted by `ticket_type_id` everywhere (Lua keys, `UPDATE`s, releases), so two concurrent
   reservations never lock rows in opposite order.
5. Event checks, for an event buyers can see: `PUBLISHED`, `now >= on_sale_at` when set, and
   `now < starts_at` (409 `event_not_on_sale`, also for a cancelled one). Checked again inside step 7,
   after its waits.
6. Lua script `reserve_stock` over all `stock:{ticket_type_id}` keys: decrement every key only if all
   have enough stock; otherwise change nothing. A cold key is warmed from PostgreSQL
   (`capacity - sold - held`) with `SET NX` and the script retried once. Redis is only a fast filter
   (409 `stock_unavailable` when it says no).
7. One PostgreSQL transaction (the source of truth for every limit):
   1. `SELECT pg_advisory_xact_lock(hashtextextended(:event_id || ':' || :identity_hash, 0))`
      serialises reservations of the same identity for the same event, whatever account they use.
      Then the key of step 3 is looked up again: a duplicate that was waiting here finds the stored
      reservation, releases its own Redis units and is answered as a replay. The same key sent for two
      events at once takes two different locks; `uq_reservations_buyer_idempotency_key` settles it (422
      `idempotency_key_reused`). A duplicate that Redis refuses in step 6 gets 409 `stock_unavailable`.
   2. `SELECT id FROM reservations WHERE buyer_id = :buyer_id AND event_id = :event_id AND status = 'HELD' FOR UPDATE`.
      A returned row answers 409 `reservation_already_active` before any ticket type is touched. If
      an expiry, a cancellation or a payment confirmation is changing that reservation, this waits
      for it while holding only the advisory lock, which none of them takes; at READ COMMITTED the
      row is then re-read and, no longer `HELD`, not returned. Why this step exists: without it, the
      insert in step 7.5 found the old reservation in `uq_reservations_buyer_event_held` while another
      transaction was changing it, and PostgreSQL made the insert wait for that transaction while F1
      held the ticket-type rows that transaction needed next, a deadlock (ticket types before
      reservation, the reverse of the order in `05-async.md`). After this step no `HELD` reservation
      of this buyer and event exists until F1 commits (only F1 creates one, and a buyer always has
      the same identity, so the advisory lock serialises it); the partial unique index stays as the
      last barrier and never makes step 7.5 wait.
      For a queued event (iteration 2) the step then locks the caller's `queue_entries` row
      `FOR SHARE` and re-checks that its `admission_jti` still equals the token's `jti` (403
      `admission_required` if a rejoin reset it), so a reservation and a rejoin of the same entry
      never both succeed (F8 step 9).
   3. Identity limit: the sum of `reservation_items.quantity` over this identity's reservations for
      the event with status `HELD` or `CONFIRMED`, plus the requested total, must be at most 6 (422
      `ticket_limit_exceeded`).
   4. For each item, in `ticket_type_id` order:
      `UPDATE ticket_types SET held = held + :q WHERE id = :id AND event_id = :event AND sold + held + :q <= capacity RETURNING price_cents`.
      A missing row means no capacity: roll back and answer 409 `stock_unavailable`.
   5. Insert `reservations` (`HELD`, `expires_at = min(now + 10 min, starts_at)`) and
      `reservation_items` with the price read from the database (never from the client). The partial
      unique index, the last barrier behind step 7.2, turns a second active reservation of the same
      buyer into 409 `reservation_already_active`. For a queued event the reservation stores the token's `jti` in
      `admission_jti`; `uq_reservations_admission_jti` turns a concurrent replay into 403
      `admission_required`. A rollback for any other reason (no stock, limits) leaves the token
      unused, so it stays valid until it expires.
8. After commit, enqueue `expire_reservation(reservation_id)` with the time left until `expires_at` (at
   most 600 s), which the message waits in RabbitMQ (`05-async.md`, "Waiting"; ADR 0016). If the
   broker does not take it, the failure goes to `FailureLog` and the answer is still 201: the sweep
   finds the reservation.
9. Return 201 with the reservation, `expires_at` and `server_time` (the front computes the countdown
   from their difference, not from the device clock). Fields in `06-api.md`.
10. After step 6 the Redis units are released only when the transaction certainly stored nothing: any
    error before COMMIT is sent (a refusal, `statement_timeout`, a connection lost in an earlier
    statement, a cancellation) or a COMMIT that PostgreSQL refused. From the moment COMMIT is sent, a
    lost connection, a timeout, a cancellation or an SQLSTATE of class 08, 57 or 58 is an unknown
    outcome (`CommitOutcomeUnknown`, `15-errors.md`): nothing is released, `commit.outcome_unknown` is
    audited (`14-logging.md`), the answer is 503 and the client retries with the same key. If a
    release fails, the failure goes to `FailureLog` and the original answer stands. An unanswered `reserve_stock` is not repeated or released either (503).
    `reconcile_stock` repairs the counter in every one of these cases, normally in about 10 minutes:
    missing units are added only when two runs see them (`05-async.md`; ADR 0017).

The partial unique index makes the "one active reservation" rule hold under concurrency; the
`CHECK (sold + held <= capacity)` constraint is the last barrier.

### Ending a hold: expiry and cancellation

- `expire_reservation` (05-async) locks the reservation row; if it is `HELD` and `expires_at <= now`
  it sets `EXPIRED`, decrements `held` per item (in `ticket_type_id` order), writes outbox
  `ReservationExpired`, and after commit increments the abandonment counter (S-23) and then releases
  the Redis stock. If it is `HELD` but not due, it sends itself again with the time left,
  after its transaction: a hold that ends when the event starts comes back every 30 s (ADR 0016). Any
  other state is a no-op. If Redis fails after the commit, each of the two steps reports its own
  failure to `FailureLog` and the task finishes: a retry would find `EXPIRED` and do nothing. The
  count goes first because `reconcile_stock` repairs the stock and nothing repairs the count.
- `sweep_expired_reservations` (Beat, every 60 s) enqueues `expire_reservation` for every `HELD`
  reservation with `expires_at < now - 60 s`, so a lost or delayed message never leaves a
  reservation (and its stock) held forever. With a healthy broker and worker, a hold whose timer was
  lost ends at most about 2 minutes after `expires_at` (60 s of margin and 60 s of period), plus one
  minute for every 500 overdue holds ahead of it.
- `DELETE /api/v1/reservations/{id}` (buyer, owner; 404 for anybody else): locks the reservation row,
  sets `CANCELLED` and decrements `held`; after commit it does the same two steps as an expiry. A hold
  past its `expires_at` that is still `HELD` can be cancelled. `CONFIRMED` and `EXPIRED` answer 409
  `reservation_not_held`. It writes no outbox event.
- A cancellation and an expiry of the same hold both lock its row first. The second one finds it no
  longer `HELD`, so the units are released once and one abandonment is counted.
- `DELETE` on a `CANCELLED` reservation answers 204 and changes nothing: no second
  `reservation.cancelled` event, abandonment count or Redis release. So a client that got a 503 can
  repeat it. If the first COMMIT was stored, the answer is that 204; if not, the reservation is
  cancelled now, or 409 if it expired meanwhile. After an unknown COMMIT `commit.outcome_unknown`
  is audited, nothing is counted or released, and the repeat cannot know it: `reconcile_stock` repairs the units and the count is lost
  (`11-security.md`).
- A `POST` sent together with the `DELETE` may get 409 `stock_unavailable` for the last units, which return
  to Redis after the commit, or pass the penalty check just before the count is written: one extra
  hold, and then the penalty applies.

## F2 · Pay (CU-07)

1. `POST /api/v1/reservations/{id}/checkout`, in one transaction: read the reservation without a lock
   (404 unless it is the caller's), then lock it `FOR UPDATE` and read it again: it must be `HELD` (409
   `reservation_not_held`) and `now < expires_at` (409 `reservation_expired`), with the clock read
   after the wait. Idempotent: if a `PENDING` payment already exists for the reservation, return it
   again (200), whether or not it already has a stored decision; otherwise create `payments`
   (`PENDING`, `provider_ref = new_id()`, `amount_cents` = the reservation's total,
   `currency = "ARS"`) and answer 201. The payment is looked up with a plain `SELECT` before any
   insert, because checkout must never wait for a payment row (`05-async.md`); the reservation lock
   settles a concurrent double click, and the partial unique index is only the last barrier. If
   `fake_gateway_enabled` is false nobody could pay: 503 `service_unavailable` for a new and for an
   existing payment, and nothing is created. That comes after the 404 and the 409, so the setting
   changes no other answer.
   Body in both cases: `{"payment_id", "redirect_url": "/fake-gateway/{payment_id}"}`.
2. The fake gateway router exists only when `fake_gateway_enabled=true`. The page shows the amount and
   four named test cards (`12-bot-defense.md`). Approve / Reject calls
   `POST /api/v1/fake-gateway/payments/{payment_id}/decision` with
   `{"decision": "approve"|"reject", "test_card": "<id>"}` (payment must be `PENDING`, else 409
   `payment_not_pending`), which enqueues `send_fake_webhook(payment_id, decision, test_card)` with a
   2–5 s random countdown.
3. `send_fake_webhook` posts to `POST /api/v1/webhooks/payments` through the Compose network
   (`settings.internal_api_url`, e.g. `http://api:8000`), never through CloudFront, with body
   `{"provider_ref", "status": "approved"|"rejected", "amount_cents", "currency", "payment_fingerprint"}`
   (`payment_fingerprint = HMAC-SHA256(identity_pepper, test_card)`, opaque like a real provider's) and
   headers `X-Signature-Timestamp: <unix seconds>` and
   `X-Signature: sha256=<hex HMAC of "<timestamp>.<raw body>" with webhook_hmac_secret>` (S-03).
   Because this call does not cross CloudFront, it also sends the current `X-Origin-Verify` value
   and `Host: api`; `api` is in the `TrustedHostMiddleware` list.
4. The webhook route has no authentication dependency and no IP rate limit (it may arrive without
   `CloudFront-Viewer-Address`); the HMAC is its authentication. It rejects with 401
   `invalid_signature` when the signature does not match any of the active secrets (constant-time
   compare) or the timestamp is more than 300 s away from now, verified over the raw body before
   parsing. The body becomes a domain `PaymentResult` (anti-corruption layer), and the decision is
   **stored before the 202** (ADR 0019): one `UPDATE` writes `raw_payload` (only the five validated
   fields), `payment_fingerprint`, `decided_at` and `recover_at = now + 60 s`
   `WHERE provider_ref = :ref AND status = 'PENDING' AND raw_payload IS NULL`. Only after a known
   COMMIT does it enqueue `process_payment(payment_id)` on the `payments` queue.

   | Case | Answer |
   | --- | --- |
   | Stored; enqueued, or the enqueue failed or is unknown | 202, `payment.webhook_accepted`; the failure goes to `FailureLog` and the sweep sends it again |
   | PostgreSQL fails, or the COMMIT is unknown | 503, nothing enqueued; the provider repeats it |
   | The same decision again (all five fields equal) | 202, nothing changes |
   | A different decision | 202, nothing changes: the first one stored wins; `payment.decision_conflict` |
   | Unknown `provider_ref` | 202, `payment.unknown` |
5. `process_payment(payment_id)` applies the stored decision in one transaction. It takes its locks in
   the order of `05-async.md` (advisory lock first, then rows):
   1. Read without locks the payment's `event_id` and its decision, which never change once stored. No
      such payment, no stored decision, or a payment that is not `PENDING` → `task.noop`.
   2. `SELECT pg_advisory_xact_lock(hashtextextended(:event_id || ':' || :payment_fingerprint, 0))`.
   3. Lock the payment row; no longer `PENDING` → `task.noop`. Then lock the reservation row, and only
      then read the clock and the units of the card.
   4. Decide, first match wins:
   - `status = rejected` → payment `REJECTED` (`payment.rejected`); the reservation stays `HELD` and the
     buyer may check out again until it expires;
   - `status = approved` and one of these → payment `REFUNDED` with its `refund_reason`, in one `UPDATE`,
     outbox `PaymentRefunded`, audit `payment.refunded`; the reservation is not touched:

     | Condition | `refund_reason` | Audit event before `payment.refunded` |
     | --- | --- | --- |
     | The amount differs from the payment's | `amount_mismatch` | `payment.mismatch` (S-03) |
     | The currency differs | `currency_mismatch` | `payment.mismatch` (S-03) |
     | The reservation is not `HELD` | `reservation_not_held` | – |
     | `now >= expires_at` | `reservation_expired` | – |
     | The units of `CONFIRMED` reservations of this event paid with an `APPROVED` payment of the same card, plus this reservation's, exceed 6 | `limit_exceeded` | `payment.limit_exceeded` (S-22) |

   - otherwise → payment `APPROVED`, reservation `CONFIRMED`, one
     `UPDATE ticket_types SET held = held - :q, sold = sold + :q WHERE id = :id AND held >= :q` per item
     in `ticket_type_id` order, one `tickets` row per unit (`PENDING_PDF`, `jti = new_id()`,
     `recover_at = now + 60 s`), outbox `ReservationConfirmed`; audit `payment.approved` and
     `reservation.confirmed`. The sweep of tickets without a PDF finds them (Day 4C); from then on the
     task also enqueues `generate_ticket_pdf` per ticket after the commit.

   An `UPDATE` of `ticket_types` that does not change exactly one row, or an illegal transition of the
   payment or the reservation, can only be a bug: everything is rolled back and the task ends in
   `task.failed`, never as a success or a noop.
6. On confirmation the Redis stock stays decremented (it is now sold).

## F3 · Issue tickets and notify (CU-08, CU-10)

1. `generate_ticket_pdf(ticket_id)` on the `tickets` queue: no-op unless `PENDING_PDF`.
2. Sign the QR token with `TicketSigner` (EdDSA, Ed25519): header `kid` = the current signing key id
   (`qr_signing_kid`, e.g. `"qr-1"`), `typ="tl-ticket+jwt"`;
   claims `iss="ticketlab"`, `aud="ticketlab-door"`, `sub=ticket_id`, `evt=event_id`, `jti`, `iat`,
   `exp = starts_at + 12 h`. No personal data in the token (S-14).
3. Render the PDF with `qrcode` + `reportlab`: event title, venue, city, start time, ticket type,
   ticket id and the holder's email (the ticket is bound to that account, business rule 14); from
   iteration 2, also the masked DNI `**.***.123` built from `users.dni_suffix`, only when the holder
   has verified their DNI (S-29). The QR token never carries either. Every
   user-supplied string goes through `xml.sax.saxutils.escape` before reaching a `Paragraph`; no
   `<img>` or links built from data (S-04). Upload to `tickets/{event_id}/{ticket_id}.pdf`
   (deterministic key).
4. Set `ISSUED`, `pdf_key`, `issued_at` and write outbox `TicketIssued`.
5. `relay_outbox` (Beat, every 10 s, exactly one Beat process) selects unpublished rows with
   `FOR UPDATE SKIP LOCKED`, publishes them through `EventPublisher` and sets `published_at`;
   failures increase `attempts`.
6. EventBridge rule `notifiable` (`ReservationExpired`, `TicketIssued`, `PaymentRefunded`) → SQS
   `ticketlab-notifications` → Lambda `notifications`, which validates `source` and the detail schema
   and writes with `attribute_not_exists(sk)` (S-13). Title and body come from fixed Spanish templates
   per event type ("Tu entrada está lista", "Tu reserva venció", "Reintegramos tu pago"); no
   user-written text is copied into a notification.
7. The front polls `GET /api/v1/me/notifications` every 15 s; the API queries `notifications` by the
   caller's `users.id`, the same id the outbox payloads carry as `buyer_id` and `holder_id`.

## F4 · Door check-in (CU-11)

1. The assigned person opens `/door` on a phone browser, picks one of `GET /api/v1/me/door-events`,
   and `html5-qrcode` reads the QR (manual entry fallback).
2. The front calls `POST /checkin` with `{"token", "event_id", "gate"}`; CloudFront forwards it with
   `X-Origin-Verify` to API Gateway, whose JWT authorizer validates the Cognito token (signature,
   issuer, audience, expiry).
3. Lambda `checkin` verifies `X-Origin-Verify` (403 otherwise), takes `sub` from the authorizer claims
   and runs `GetItem door_access(event_id, staff_subject = sub)` (403 `not_assigned` otherwise; S-02,
   S-28). The item's `staff_id` (`users.id`) becomes `actor_id` in the logs and `staff_id` in
   `checkins`; without an item the denial logs only `subject_hash`.
4. It verifies the QR with the public key cached by `kid`, `algorithms=["EdDSA"]`, and checks `typ`,
   `iss`, `aud`, `exp` and `evt == event_id` (422 `ticket_invalid` for any signature or claim failure;
   422 `ticket_wrong_event` when the signature is valid but `evt` differs).
5. `PutItem` on `checkins` with `attribute_not_exists(ticket_id)`. Success → 200
   `{"result": "valid", "ticket_id", "scanned_at"}`. Conditional failure → read the item: `REVOKED`
   → 409 `ticket_revoked`; otherwise 409 `already_checked_in` with `scanned_at`. Failures are problem
   details (`15-errors.md`) that keep `result` as an extension for the scanner.
6. Every outcome is audited (`checkin.accepted`, `checkin.duplicate`, `checkin.revoked`,
   `checkin.ticket_invalid`, `authz.denied`; `14-logging.md`), never with token contents.
7. Locally, the Vite proxy sends `/checkin` to `POST /api/v1/dev/checkin`. The shim verifies the dev
   token with `DevTokenVerifier`, builds the same API Gateway HTTP API (payload v2) event (claims `iss`
   and `sub`, `requestContext.requestId`, the local `X-Origin-Verify` value) and calls the handler
   module against DynamoDB Local (see "Local execution of the Lambda handlers" in
   `02-architecture.md`), so `door_access` is keyed by the dev `sub` exactly as it is keyed by the
   Cognito `sub` in AWS.

Check-in never touches PostgreSQL or the VPC: validity is cryptographic plus one assignment lookup.
Camera access requires a secure context: HTTPS (the CloudFront domain) or `localhost`.

## F5 · Publish and search (CU-04, CU-05)

1. `POST /api/v1/events/{id}/publish`: event must be `DRAFT`, owned by the caller, have at least one
   ticket type and a future `starts_at`. The transaction locks the event row `FOR UPDATE`, as every
   edit and ticket type change does, so the ticket types it announces are the ones that exist. Set
   `PUBLISHED`, increment `version`, write outbox `EventPublished` with the full search document.
   A refusal answers 422 `event_not_publishable` listing every reason that applies (`not_draft`,
   `no_ticket_types`, `starts_at_past`); the log carries the first one.
   After commit, initialise the `stock:*` keys with `SET NX`: a reservation may already have loaded
   and decremented a key, which plain `SET` would overwrite. If Redis fails at this point the event
   is published all the same: the service reports the failure through `FailureLog`, answers 200, and
   the first reservation loads the missing key (F1 step 6). From Day 5, when the cache exists, publish
   also deletes `cache:event:{id}`. Every later change to a published event (PATCH of the
   editable fields, poster confirmation) increments `version` and writes `EventUpdated`.
   The index `events` is created with an explicit mapping (`lambdas/search_indexer/mapping.json`:
   `title` and `description` as `text`, `city` as `keyword` on a lower-cased normaliser, `starts_at`
   as `date`, `status` as `keyword`) by `make search-init` locally and by the `opensearch` step of
   `/aws-provision`; the indexer never creates it implicitly.
2. Rule `EventPublished|EventUpdated` → Lambda `search_indexer`, which indexes with
   `version=<events.version>` and `version_type=external`, so an older event never overwrites a
   newer document (S-13). It never calls back into the API. Locally the publisher calls the indexer
   module directly.
3. `GET /api/v1/events/search` uses `simple_query_string` on title and description with typed
   filters (city, date range, only `PUBLISHED`, `starts_at >= now` by default); `q` ≤ 100 characters,
   `page` ≤ 50 (S-10). Prices and availability are hydrated from PostgreSQL and Redis. Results are
   cached for 60 s per normalised query; only public data is cached. OpenSearch down answers 503
   `service_unavailable` (no fallback to PostgreSQL search).

## F6 · Assign door staff (CU-15)

1. `PUT /api/v1/organizer/events/{id}/door-staff` with `{"email"}`; caller must own the event; at
   most 20 assignments per event (422 `validation_error`).
2. Normalise the email (trim, lower-case, Unicode NFC) and upsert `event_staff`; commit.
3. If a user with that email exists, set `staff_id`, then write `door_access` with
   `staff_subject = users.auth_subject`, `staff_id = users.id`, `granted_by` and `granted_at` through
   `DoorAccessRegistry` (an idempotent `PutItem`) and set `synced_at`. If the DynamoDB write fails,
   log `dependency.unavailable` and leave `synced_at` empty; the answer does not change. Otherwise the
   row stays pending; provisioning (F0 step 5) completes it.
4. Self-healing: `GET /api/v1/me` and `GET /api/v1/me/door-events` repeat, for the caller only, the
   write of every row with the caller's email and no `synced_at` (pending or failed), idempotently.
   The scanner screen always calls `GET /me/door-events` first, so a staff member who can open the
   scanner has a synced assignment.
5. Always answer 202 with the same body, whether or not the account exists and whether or not the
   DynamoDB write succeeded (no enumeration). Rate limit: 30 assignments per hour per organizer.
6. `GET /api/v1/organizer/events/{id}/door-staff` lists the assigned emails and `created_at` only.
   It never says whether an account exists or the assignment is active, which would undo step 5.
7. `DELETE /api/v1/organizer/events/{id}/door-staff/{email}` revokes access and fails closed: it
   deletes the DynamoDB item first (key from the staff user's `auth_subject`) and then the row; if the
   DynamoDB delete fails it answers 503 `service_unavailable` and keeps the row, so the organizer
   retries and access is never left behind silently. Unknown emails answer 204 as well.
   Both operations are audited.

## F7 · Upload poster (CU-03)

1. `POST /api/v1/events/{id}/poster-upload` with `{"content_type": "image/jpeg"|"image/png"}`; caller
   must own the event. Returns a presigned POST (5 min) for key
   `posters/original/{event_id}/{new_id()}.{jpg|png}` with conditions: exact `Content-Type`,
   `content-length-range` 1–5,242,880 bytes (S-07).
2. The front uploads directly to S3 (MinIO locally).
3. `POST /api/v1/events/{id}/poster-confirm` with `{"key"}`: the key must match the prefix for that
   event. The API reads the first 16 bytes, checks the JPEG or PNG signature and size; on failure it
   deletes the object and answers 422 `invalid_upload`; on success it stores `poster_key`, bumps
   `version`, writes `EventUpdated` when the event is published, and deletes the previous poster
   object if there was one.
4. CloudFront serves `/posters/*` from the media bucket (the URL path equals the object key) with
   `X-Content-Type-Options: nosniff`; the origin access control policy allows `s3:GetObject` only on
   `posters/*`, so `tickets/*` is never reachable through CloudFront. The front builds the image URL
   as `/` + `poster_key`.

## F8 · Virtual waiting room (CU-17, iteration 2)

Pre-queue lottery drawn at `on_sale_at` (S-21, S-30, ADR 0013). `queue_entries` in PostgreSQL is the
source of truth; the Redis sorted set `wr:{event_id}:queue` is a cache for `ZRANK` and polling that
can be rebuilt from it at any time.

1. The event page shows "Join the queue" when `queue_enabled` and `now >= on_sale_at - prequeue_minutes`,
   and shows the identity cutoff (`identity_cutoff_at`) with a link to `/me/identity` while the caller
   has no verified DNI. The front renders the Turnstile widget and calls
   `POST /api/v1/events/{id}/queue` with the token.
2. Checks, in order: `IdentityLevelGuard` (DNI verified, else 403 `identity_verification_required`),
   `IdentityCutoffGuard` (`identity_verified_at <= identity_cutoff_at`, else 403
   `identity_verified_too_late` with `cutoff_at`), Turnstile `siteverify` (S-25), `RiskPolicy` (S-24),
   the pre-queue window (409 `event_not_on_sale` before it) and not sold out.
3. Join: one PostgreSQL transaction at READ COMMITTED.
   1. `SELECT pg_advisory_xact_lock_shared(hashtextextended('wr:' || :event_id, 0))`.
   2. `INSERT INTO queue_entries (event_id, identity_hash, joined_at) VALUES (:event_id, :identity_hash, clock_timestamp()) ON CONFLICT (event_id, identity_hash) DO NOTHING`.
      `clock_timestamp()` is read after the lock is held; `now()` would be the transaction start,
      which can be earlier. One clock, the database's, decides who is in the draw.
   3. Commit. Then, only for a late entry (`joined_at >= on_sale_at`), `ZADD GT` its score (step 5) to
      `wr:{event_id}:queue`. An entry dated before `on_sale_at` writes nothing to Redis: it has no
      position until the draw.

   Answer 202 `{status, opens_at}` with `opens_at = on_sale_at` and `status` computed as in step 6,
   never with a token. The response schema has no position field. Joining twice inserts nothing and
   gets the same answer. Audit `queue.joined`.
4. Draw: the Beat task `draw_due_queues` (every 10 s) lists, without locks, the events with
   `queue_enabled`, `PUBLISHED`, `on_sale_at <= now()` and `queue_drawn_at IS NULL`, and runs the
   `DrawWaitingRoom` service once per event, in one transaction at READ COMMITTED:
   1. `SELECT pg_advisory_xact_lock(hashtextextended('wr:' || :event_id, 0))` (exclusive). It waits for
      the joins in flight; a join that arrives later waits for the draw, so its `clock_timestamp()` is
      after `on_sale_at` and it is a late entry.
   2. `SELECT ... FROM events WHERE id = :event_id AND queue_drawn_at IS NULL FOR NO KEY UPDATE`. No row
      means another run already drew this event: stop.
   3. In a new statement, `SELECT identity_hash FROM queue_entries WHERE event_id = :event_id AND joined_at < :on_sale_at`.
   4. Shuffle the list in Python with `secrets.SystemRandom().shuffle()`, write `position` 0..n-1 and
      `events.queue_drawn_at = clock_timestamp()`, and commit. Audit `queue.drawn` (`count`).
   5. After the commit, load the Redis cache (step 5).

   Why READ COMMITTED: each statement sees every row committed before it started, so the read in
   step 4.3 includes the joins that committed while step 4.1 was waiting. Under REPEATABLE READ or
   SERIALIZABLE the snapshot is taken at the first statement, the lock call itself, before it waits,
   and those joins would be missed: the same race again. PostgreSQL's default is READ COMMITTED; the
   join and the draw must never raise it.

   Why the advisory lock comes first and the event row is locked `FOR NO KEY UPDATE`: the insert into
   `queue_entries` checks its foreign key with `FOR KEY SHARE` on the event row. A draw that held
   `FOR UPDATE` on that row while waiting for the advisory lock, and a join that held the advisory
   lock in shared mode while waiting for the row, would wait on each other; PostgreSQL detects that
   deadlock and aborts one of them, which is still a failure. Taking the advisory lock first follows
   the lock order in `05-async.md`, and `FOR NO KEY UPDATE` does not conflict with `FOR KEY SHARE`.

   The draw is never scheduled with a Celery countdown: `on_sale_at` can be days away, far beyond
   RabbitMQ's acknowledgement timeout (`05-async.md`).
5. Redis cache. Every score is derived from `queue_entries`: a drawn entry scores its `position`; a
   late entry scores `LATE_BASE + microseconds from on_sale_at to joined_at`, with
   `LATE_BASE = 10**12`, above any possible draw size, so every late entry ranks behind every drawn
   one. Equal scores are ordered by member (`identity_hash`), the same way on every rebuild. Every
   write is `ZADD GT` (a score can only move up), so writes commute and can be repeated safely.
   Loading the cache: `SET lock:wr:{event_id}:load <token> NX EX 30`, `ZADD GT` every entry in batches,
   then `SET wr:{event_id}:drawn <queue_drawn_at epoch ms>`; the queue keys expire when the event ends.
   The draw loads the cache right after its commit; any request that finds `queue_drawn_at` set but
   `wr:{event_id}:drawn` missing (Redis restarted, or the draw died after committing) runs the same
   load and logs `queue.cache_rebuilt`. A caller that does not get the load lock answers `drawing`
   with a short `retry_after_s`. The 30 s expiry keeps a crashed loader from blocking the queue, and a
   second load running in parallel is harmless.
6. The front polls `GET /api/v1/events/{id}/queue/me` every `retry_after_s` seconds. `status` is
   `waiting_for_draw` before `on_sale_at`; `drawing` from `on_sale_at` until the draw is committed and
   the cache loaded; then `queued` with `position = ZRANK`, or `admitted` when
   `ZRANK < floor((now - queue_drawn_at) / 60 s * admission_rate_per_min)`. A caller with an entry in
   `queue_entries` but missing from the sorted set (the process died between the commit and its
   `ZADD`) is re-added from the row before answering; a caller with no entry gets 404 `not_found`.
   Once admitted, the entry's token decides the status: `admitted` with the token while it is valid
   and unused; `admission_used` once a reservation carries its `jti`, with `reservation_id` while that
   reservation is `HELD` (the front goes to it) and otherwise no token (the turn is over);
   `admission_expired` when it expired unused (the front offers to rejoin, step 9).
7. Admission token (S-21). The first `queue/me` that finds the caller admitted runs
   `UPDATE queue_entries SET admission_jti = :new_jti, admission_issued_at = now() WHERE event_id = :event_id AND identity_hash = :identity_hash AND admission_jti IS NULL RETURNING admission_jti, admission_issued_at`
   (audit `admission.issued`). The token is built from the row: `jti = admission_jti`,
   `iat = admission_issued_at`, `exp = iat + 10 min`, HS256 with `admission_secret`. It is therefore
   deterministic: a caller who polls again, for example after a lost response, or whose concurrent
   poll's update returned no row, reads the stored values and gets the same token, so nothing burns
   the turn. One entry has at most one token at a time.
8. The front goes to the event page and reserves with `X-Admission-Token` (F1 steps 3 and 7).
9. Rejoin. Allowed only when the entry's token has expired and no reservation carries its `jti`. A
   token whose reservation later expired or was cancelled does not qualify: the identity had its
   turn, the abandonment penalty (S-23) covers that case, and allowing it would make "reserve and let
   it expire" a free way back into the queue. `POST /queue` from such an identity runs one
   transaction at READ COMMITTED:
   1. The shared waiting-room advisory lock, as in a join.
   2. `SELECT ... FROM queue_entries WHERE event_id = :event_id AND identity_hash = :identity_hash FOR UPDATE`;
      it waits for a reservation in flight that holds the row `FOR SHARE` (F1 step 7.2).
   3. In a new statement, re-check that the token expired and that no reservation carries its `jti`.
      If either fails, nothing changes and the answer is the same as joining twice.
   4. `UPDATE` the row: `position = NULL`, `joined_at = clock_timestamp()`, `admission_jti = NULL`,
      `admission_issued_at = NULL`; commit; audit `queue.rejoined`.

   After the commit, `ZADD GT` moves the entry to the back. When its turn comes again, step 7 issues
   one new token; the old token stays rejected because its `jti` no longer matches the entry. There is
   no cap on rejoins: going to the back is the cost. A reservation and a rejoin of the same entry
   never both succeed: whichever locks the row first wins, and the other sees its result.
10. Sold-out events answer `{sold_out: true}` and stop the polling.

## F9 · Verify national ID (CU-18, iteration 2)

A simulated identity provider behind `fake_kyc_enabled`, built like the fake payment gateway (S-29,
ADR 0014). The DNI is never stored in clear, logged or put in a URL.

1. On `/me/identity` the buyer enters the DNI; the front calls `POST /api/v1/me/identity-verification`
   with `{dni}`. The request model normalises it to digits only (dots and spaces removed) and requires
   7 or 8 digits (422 `validation_error`). The caller gets 409 `identity_already_verified` when already
   verified and 409 `identity_verification_pending` while a verification is `PENDING` (the partial
   unique index `uq_identity_verifications_user_pending` settles a double click). Rate limit: 3 per day
   per identity.
2. The service computes `dni_hash = HMAC-SHA256(dni_pepper, dni)` and `dni_suffix` (last 3 digits),
   inserts `identity_verifications` (`PENDING`, `provider_ref = new_id()`), calls
   `IdentityVerifier.start_verification(user_id, dni)` and answers 201 with the `VerificationSession`
   `{verification_id, redirect_url: "/fake-kyc/{verification_id}"}`. Audit `identity.verification_started`.
3. The fake page `/fake-kyc/:sessionId` reads `GET /api/v1/fake-kyc/sessions/{id}` (owner only) and
   shows the masked DNI and four named test outcomes: `approve`, `reject_mismatch`,
   `reject_unreadable` and `manual_review`. `POST /api/v1/fake-kyc/sessions/{id}/decision` with
   `{outcome}` (409 `identity_verification_not_pending` unless `PENDING`) enqueues
   `send_fake_kyc_webhook(verification_id, outcome)` with a 2–5 s random countdown and answers 202.
4. `send_fake_kyc_webhook` posts to `POST /api/v1/webhooks/identity` through the Compose network
   (`settings.internal_api_url`), never through CloudFront, with body
   `{"provider_ref", "status": "approved"|"rejected"|"manual_review", "reason": "mismatch"|"unreadable"|null}`
   and the same `X-Signature-Timestamp` and `X-Signature` headers as F2 step 3, computed with the
   current `kyc_webhook_hmac_secrets` value. It also sends `X-Origin-Verify` and `Host: api`.
5. The webhook route works like F2 step 4: no authentication dependency and no IP bucket; 401
   `invalid_signature` when the signature matches none of the active secrets or the timestamp is more
   than 300 s away, verified over the raw body before parsing. Otherwise it stores nothing, answers
   202, enqueues `process_identity_result(provider_ref, status, reason)` on `default` and audits
   `identity.webhook_accepted`.
6. `process_identity_result` validates the payload into a domain `IdentityResult` (anti-corruption
   layer) and, in one transaction, locks the verification row and then the user row:
   - unknown `provider_ref` → audit `identity.verification_unknown` and stop;
   - verification not `PENDING` → no-op (`task.noop`);
   - `manual_review` → stays `PENDING` (`task.noop`); the fake page can still decide it later;
   - `rejected` → `REJECTED` with reason `mismatch` or `unreadable` and `decided_at`; audit
     `identity.verification_rejected`;
   - `approved` → if another user already holds the same `dni_hash`, or `uq_users_dni_hash` refuses
     the update because two approvals raced (caught in a savepoint), `REJECTED` with reason
     `dni_already_bound`, audited as `identity.verification_rejected`; otherwise set `users.dni_hash`,
     `users.dni_suffix` and `users.identity_verified_at = now()`, mark the verification `APPROVED` with
     `decided_at`, and audit `identity.verified`.
7. The front polls `GET /api/v1/me/identity-verification`: `{status: "none"|"pending"|"approved"|"rejected", dni_suffix?}`
   for the caller's latest verification (`dni_suffix` only when approved). A rejection never says why,
   so the endpoint cannot reveal that a DNI is already registered (S-29). After a rejection the buyer
   may start again, within the rate limit.
