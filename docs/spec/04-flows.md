# 04 · Flows

Nine flows (F0 to F8) cover the general use case. F0 resolves who is calling; F1 and F2 are the technical core: concurrency, the timer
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
  A->>C: expire_reservation(countdown=600)
  A-->>F: 201 + expires_at
  F->>A: POST /reservations/{id}/checkout
  A-->>F: redirect URL
  F->>G: approve payment
  G->>A: POST /webhooks/payments (timestamp + HMAC)
  A-->>G: 202
  A->>C: process_payment(provider_ref)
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
   from the S-22 canonical form and `INSERT ... ON CONFLICT (auth_issuer, auth_subject) DO NOTHING`,
   then select again (two concurrent first requests end with one row). Pending `event_staff` rows for
   that email get their `staff_id`, and the matching `door_access` items are written (F6). Audit
   `user.provisioned`.
6. Email or identity already linked to another (`iss`, `sub`): the insert violates `users.email` or
   `uq_users_issuer_identity` (for example a Cognito user deleted and created again, or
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

1. `POST /api/v1/reservations` with `event_id`, `items: [{ticket_type_id, quantity}]` and the
   `Idempotency-Key` header (1–64 characters from `[A-Za-z0-9_-]`). The API computes
   `idempotency_fingerprint` (SHA-256 of `event_id` and the items sorted by `ticket_type_id`). If
   (`buyer_id`, key) already exists with the same fingerprint, return that reservation with 200
   (`reservation.replayed`); with a different fingerprint, answer 422 `idempotency_key_reused`
   (`idempotency.key_reused`). A concurrent duplicate that loses the unique-index race is answered the
   same way after reading the winner's row.
2. GCRA rate limits in Redis: 5 per minute per identity and 20 per minute per client IP, as independent buckets (S-05).
3. Anti-bot chain (`12-bot-defense.md`): MVP checks that no abandonment penalty is active (S-23).
   Iteration 2 adds a valid single-use `X-Admission-Token` for queued events (S-21) and the `RiskPolicy`
   score, which may require `X-Human-Token` (S-24, S-25).
4. Request validation: 1 to 6 items, distinct `ticket_type_id`s, each quantity 1 to 6 and a total of
   at most 6 (422 `validation_error`); every ticket type belongs to the event (422
   `unknown_ticket_type`). Items are processed sorted by `ticket_type_id` everywhere (Lua keys,
   `UPDATE`s, releases), so two concurrent reservations never lock rows in opposite order.
5. Event checks: `PUBLISHED`, `now >= on_sale_at` when set, and `now < starts_at` (409
   `event_not_on_sale`).
6. Lua script `reserve_stock` over all `stock:{ticket_type_id}` keys: decrement every key only if all
   have enough stock; otherwise change nothing. A cold key is warmed from PostgreSQL
   (`capacity - sold - held`) with `SET NX` and the script retried once. Redis is only a fast filter
   (409 `stock_unavailable` when it says no).
7. One PostgreSQL transaction (the source of truth for every limit):
   1. `SELECT pg_advisory_xact_lock(hashtextextended(:event_id || ':' || :identity_hash, 0))`
      serialises reservations of the same identity for the same event, whatever account they use.
   2. Identity limit: the sum of `reservation_items.quantity` over this identity's reservations for
      the event with status `HELD` or `CONFIRMED`, plus the requested total, must be at most 6 (422
      `ticket_limit_exceeded`).
   3. For each item, in `ticket_type_id` order:
      `UPDATE ticket_types SET held = held + :q WHERE id = :id AND event_id = :event AND sold + held + :q <= capacity RETURNING price_cents`.
      A missing row means no capacity: roll back and answer 409 `stock_unavailable`.
   4. Insert `reservations` (`HELD`, `expires_at = min(now + 10 min, starts_at)`) and
      `reservation_items` with the price read from the database (never from the client). The partial
      unique index turns a second active reservation of the same buyer into 409
      `reservation_already_active`.
8. After commit, enqueue `expire_reservation(reservation_id)` with `countdown` = seconds until
   `expires_at` (at most 600).
9. Return 201 with the reservation, `expires_at` and `server_time` (the front computes the countdown
   from their difference, not from the device clock).
10. If anything fails after step 6, release the Redis stock in a `finally` (`release_stock`). If the
    process dies in between, `reconcile_stock` repairs the counter within 5 minutes.

The partial unique index makes the "one active reservation" rule hold under concurrency; the
`CHECK (sold + held <= capacity)` constraint is the last barrier.

### Ending a hold: expiry and cancellation

- `expire_reservation` (05-async) locks the reservation row; if it is `HELD` and `expires_at <= now`
  it sets `EXPIRED`, decrements `held` per item (in `ticket_type_id` order), writes outbox
  `ReservationExpired`, and after commit releases the Redis stock and increments the abandonment
  counter (S-23). If it is `HELD` but arrives early (clock skew), it re-enqueues itself with the
  remaining seconds; any other state is a no-op.
- `sweep_expired_reservations` (Beat, every 60 s) enqueues `expire_reservation` for every `HELD`
  reservation with `expires_at < now - 30 s`, so a lost or delayed countdown message never leaves a
  reservation (and its stock) held forever.
- `DELETE /api/v1/reservations/{id}` (buyer, owner): only `HELD` (409 `reservation_not_held`
  otherwise); sets `CANCELLED`, decrements `held`, releases Redis stock and increments the
  abandonment counter exactly like an expiry (S-23).

## F2 · Pay (CU-07)

1. `POST /api/v1/reservations/{id}/checkout`: reservation must be `HELD` (409
   `reservation_not_held`) and `now < expires_at` (409 `reservation_expired`). Idempotent: if a
   `PENDING` payment already exists for the reservation, return it again (200); otherwise create
   `payments` (`PENDING`, `provider_ref = new_id()`, `amount_cents = reservations.total_cents`,
   `currency = "ARS"`; the partial unique index settles a concurrent double click) and answer 201.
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
   parsing. It stores nothing, answers 202 and enqueues
   `process_payment(provider_ref, status, amount_cents, currency, payment_fingerprint)` on the
   `payments` queue.
5. `process_payment` validates the payload into a domain `PaymentResult` (anti-corruption layer) and,
   in one transaction, locks the payment row, then the reservation row (always in that order), and
   decides:
   - payment unknown → audit `payment.unknown` and stop;
   - payment already `APPROVED`, `REJECTED` or `REFUNDED` → no-op (`task.noop`);
   - `status = rejected` → payment `REJECTED` (`payment.rejected`); the reservation stays `HELD` and the
     buyer may check out again until it expires;
   - `status = approved`: store `payment_fingerprint` and `raw_payload`, then:
     - `amount_cents` or `currency` differ from the payment → payment `REFUNDED`, outbox
       `PaymentRefunded`, audit `payment.mismatch` (S-03);
     - reservation not `HELD` or `now >= expires_at` → payment `REFUNDED`, outbox `PaymentRefunded`;
     - take `pg_advisory_xact_lock(hashtextextended(:event_id || ':' || :payment_fingerprint, 0))`;
       if the units of `CONFIRMED` reservations of this event paid with an `APPROVED` payment carrying
       the same fingerprint, plus this reservation's units, exceed 6 → payment `REFUNDED`, outbox
       `PaymentRefunded`, audit `payment.limit_exceeded` (S-22); the reservation stays `HELD` until
       it expires;
     - otherwise → payment `APPROVED`, reservation `CONFIRMED`, `held -= quantity` and
       `sold += quantity` per item in `ticket_type_id` order, one `tickets` row per unit
       (`PENDING_PDF`, `jti = new_id()`), outbox `ReservationConfirmed`; after commit enqueue
       `generate_ticket_pdf` per ticket.
6. On confirmation the Redis stock stays decremented (it is now sold).

## F3 · Issue tickets and notify (CU-08, CU-10)

1. `generate_ticket_pdf(ticket_id)` on the `tickets` queue: no-op unless `PENDING_PDF`.
2. Sign the QR token with `TicketSigner` (EdDSA, Ed25519): header `kid` = the current signing key id
   (`qr_signing_kid`, e.g. `"qr-1"`), `typ="tl-ticket+jwt"`;
   claims `iss="ticketlab"`, `aud="ticketlab-door"`, `sub=ticket_id`, `evt=event_id`, `jti`, `iat`,
   `exp = starts_at + 12 h`. No personal data in the token (S-14).
3. Render the PDF with `qrcode` + `reportlab`: event title, venue, city, start time, ticket type,
   ticket id and the holder's email (the ticket is bound to that account, business rule 14). Every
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
   ticket type and a future `starts_at`. Set `PUBLISHED`, increment `version`, write outbox
   `EventPublished` with the full search document; after commit, initialise `stock:*` keys with
   `SET` (and invalidate `cache:event:{id}`). Every later change to a published event (PATCH of the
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

1. The event page shows "Join the queue" when `queue_enabled` and `now >= on_sale_at - prequeue_minutes`.
   The front renders the Turnstile widget and calls `POST /api/v1/events/{id}/queue` with the token.
2. The chain checks account age (≥ `min_account_age_hours`), validates Turnstile with `siteverify`, applies
   `RiskPolicy`, and runs `ZADD NX` with a random score before `on_sale_at` or `1 + epoch_ms` after.
   Answer 202 `{position, retry_after_s}`; joining twice returns the existing position.
3. The front polls `GET /api/v1/events/{id}/queue/me` every `retry_after_s` seconds. The API computes
   `admitted = floor(minutes since on_sale_at × admission_rate_per_min)` and compares it with `ZRANK`.
4. When admitted, the response carries the admission token (10 min, single use), issued once per identity.
5. The front goes to the event page and reserves with `X-Admission-Token` (F1 step 3).
6. Sold-out events answer `{sold_out: true}` and stop the polling.
