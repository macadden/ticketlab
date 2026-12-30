# 06 · API

About 30 REST endpoints under `/api/v1`, one webhook, one Lambda endpoint and an optional GraphQL
endpoint. Every request enters through CloudFront → API Gateway; `/api/*` reaches FastAPI through a
private VPC link. FastAPI's OpenAPI document (generated locally) is the contract the frontend types
are generated from.

## Endpoints

"Owner" means the caller owns the resource; anything else answers 404 `not_found`.

| Method and path | Who | Use case | Notes |
| --- | --- | --- | --- |
| `POST /api/v1/auth/dev-token` | none, `local` only | CU-01 | Body `{email, groups}` (`groups` ⊆ `["organizer"]`); 200 `{access_token, token_type: "Bearer", expires_in: 900}` with `Cache-Control: no-store`; an HS256 access token with the claims in Authentication. Not registered in `aws` |
| `GET /api/v1/me` | authenticated | CU-01 | `{id, email, roles}` of the caller (provisioned by `get_current_user` if new, F0); repeats the pending door-assignment check idempotently |
| `POST /api/v1/events` | organizer | CU-02 | Body `{title, description, city, venue, starts_at, on_sale_at?}` (`starts_at` in the future, `on_sale_at < starts_at`); creates `DRAFT`. From iteration 2 also `queue_enabled?` and `identity_lead_hours?` (0–720, default 24): `queue_enabled` defaults to `true` when `on_sale_at` is set, unless sent as `false`; `queue_enabled = true` without `on_sale_at`, or an identity cutoff (`on_sale_at - identity_lead_hours`) that is not in the future, answers 422 `validation_error` (S-21) |
| `PATCH /api/v1/events/{id}` | organizer (owner) | CU-02 | `DRAFT`: `title`, `description`, `city`, `venue`, `starts_at`, `on_sale_at` (from iteration 2 also `queue_enabled` and `identity_lead_hours`, with the same rules as on create). `PUBLISHED`: `title`, `description`, `city`, `venue` only (409 `event_not_editable` for the dates, `queue_enabled` and `identity_lead_hours`); emits `EventUpdated` when published |
| `POST /api/v1/events/{id}/ticket-types` | organizer (owner) | CU-02 | Body `{name, price_cents, capacity}`; only while `DRAFT`; at most 10 per event |
| `DELETE /api/v1/events/{id}/ticket-types/{ticket_type_id}` | organizer (owner) | CU-02 | Only while `DRAFT`; 204 |
| `POST /api/v1/events/{id}/poster-upload` | organizer (owner) | CU-03 | Presigned POST, see F7 |
| `POST /api/v1/events/{id}/poster-confirm` | organizer (owner) | CU-03 | Magic-byte validation, see F7 |
| `POST /api/v1/events/{id}/publish` | organizer (owner) | CU-04 | No body; 200 with the same representation as `GET /organizer/events/{id}`; 422 `event_not_publishable` with every reason that applies in `errors` (`not_draft`, `no_ticket_types`, `starts_at_past`); see F5. From iteration 2, a queued event whose identity cutoff has passed answers 422 `event_not_publishable` with reason `identity_cutoff_passed` |
| `GET /api/v1/events/search?q=&city=&from=&to=&page=` | public | CU-05 | `q` ≤ 100 chars, `page` ≤ 50, page size 20 |
| `GET /api/v1/events/{id}` | public | CU-05 | Published events only; availability per ticket type; cached. From iteration 2, queued events also expose `queue_enabled`, `on_sale_at` and `identity_cutoff_at` |
| `GET /api/v1/organizer/events` | organizer | CU-02 | Own events, any status, paginated |
| `GET /api/v1/organizer/events/{id}` | organizer (owner) | CU-02 | Full detail in any status, with ticket types (read from PostgreSQL, never from the search index) |
| `GET /api/v1/organizer/events/{id}/stats` | organizer (owner) | CU-02 (MVP dashboard) | Sold, held, revenue per ticket type, from PostgreSQL; CU-12 adds the CSV in iteration 2 |
| `PUT /api/v1/organizer/events/{id}/door-staff` | organizer (owner) | CU-15 | Body `{email}`; always 202 with the same body (F6) |
| `DELETE /api/v1/organizer/events/{id}/door-staff/{email}` | organizer (owner) | CU-15 | 204, also for unknown emails; 503 if the DynamoDB revocation fails (fail closed, F6) |
| `GET /api/v1/organizer/events/{id}/door-staff` | organizer (owner) | CU-15 | Emails and `created_at` only; never whether the account exists or the assignment is active |
| `POST /api/v1/events/{id}/queue` | authenticated, DNI verified before the event's cutoff, Turnstile | CU-17 (iteration 2) | Body `{turnstile_token}`; 202 `{status, opens_at}` with `status` in `waiting_for_draw`, `drawing`, `queued`; never a position (the schema has no such field); joining twice answers the same; 403 `identity_verification_required` or `identity_verified_too_late` (with `cutoff_at`); see F8 |
| `GET /api/v1/events/{id}/queue/me` | authenticated | CU-17 (iteration 2) | `{status, position?, retry_after_s, admission_token?, reservation_id?, sold_out}` with `status` in `waiting_for_draw`, `drawing`, `queued`, `admitted`, `admission_used`, `admission_expired`; `position` only from `queued`; `admission_token` only with `admitted` (the same token on every poll); `reservation_id` only with `admission_used` while that reservation is `HELD`; 404 `not_found` when the caller has not joined |
| `POST /api/v1/reservations` | authenticated | CU-06 | Header `Idempotency-Key` required (1–64 chars; same key and body → 200 with the stored reservation, same key and different body → 422 `idempotency_key_reused`; missing → 400 `idempotency_key_required`, checked after the rest of the request; malformed → 422 `validation_error`). Body `{event_id, items: [{ticket_type_id, quantity}]}`. 201 with `id`, `event_id`, `status`, `expires_at`, `server_time`, `created_at`, `currency`, `total_cents` and `items[{ticket_type_id, name, quantity, unit_price_cents}]`; never the buyer id, the key or the fingerprint. 429 `reservation_cooldown` with `Retry-After` while the abandonment penalty is active (S-23); a replay is not blocked. From iteration 2, `X-Admission-Token` for queued events and `X-Human-Token` when risk requires it |
| `GET /api/v1/reservations/{id}` | buyer (owner) | CU-06 | The same body as `POST` |
| `DELETE /api/v1/reservations/{id}` | buyer (owner) | CU-06 | 204, no body. Cancels a `HELD` reservation; counts as an abandonment (S-23). 204 with no effect if it is already `CANCELLED`; 409 `reservation_not_held` if `CONFIRMED` or `EXPIRED`; 404 if it is not the caller's |
| `POST /api/v1/reservations/{id}/checkout` | buyer (owner) | CU-07 | No body. Idempotent: 201 with a new `PENDING` payment, or 200 with the existing one, even if its decision is already stored; body `{payment_id, redirect_url}`. 409 `reservation_not_held` or `reservation_expired`; 404 if it is not the caller's; 503 `service_unavailable` with the gateway off, for a new and for an existing payment |
| `GET /api/v1/fake-gateway/payments/{id}` | buyer (owner), `fake_gateway_enabled` | CU-07 | Payment summary and the four test cards |
| `POST /api/v1/fake-gateway/payments/{id}/decision` | buyer (owner), `fake_gateway_enabled` | CU-07 | Body `{decision: "approve"|"reject", test_card}`; 202; 409 `payment_not_pending` |
| `POST /api/v1/webhooks/payments` | timestamp + HMAC | CU-07 | 202 after a valid signature; no auth dependency and no IP bucket; see F2 |
| `POST /api/v1/me/identity-verification` | authenticated | CU-18 (iteration 2) | Body `{dni}` (digits only after removing dots and spaces, 7–8 digits, else 422 `validation_error`); 201 `{verification_id, redirect_url}`; 409 `identity_verification_pending` or `identity_already_verified`; see F9 |
| `GET /api/v1/me/identity-verification` | authenticated | CU-18 (iteration 2) | `{status: "none"\|"pending"\|"approved"\|"rejected", dni_suffix?}` for the caller's latest verification; `dni_suffix` only when approved; a rejection never carries a reason (S-29) |
| `GET /api/v1/fake-kyc/sessions/{id}` | user (owner), `fake_kyc_enabled` | CU-18 (iteration 2) | Masked DNI, status and the four test outcomes |
| `POST /api/v1/fake-kyc/sessions/{id}/decision` | user (owner), `fake_kyc_enabled` | CU-18 (iteration 2) | Body `{outcome: "approve"\|"reject_mismatch"\|"reject_unreadable"\|"manual_review"}`; 202; 409 `identity_verification_not_pending` |
| `POST /api/v1/webhooks/identity` | timestamp + HMAC | CU-18 (iteration 2) | Same rules as the payment webhook with `kyc_webhook_hmac_secrets`; 202; see F9 |
| `GET /api/v1/me/tickets` | authenticated | CU-09 | |
| `GET /api/v1/tickets/{id}/download-url` | holder | CU-09 | Presigned GET, 5 min, `Content-Disposition: attachment`; 409 while `PENDING_PDF` |
| `GET /api/v1/me/notifications` | authenticated | CU-10 | Reads DynamoDB by the caller's `users.id` |
| `POST /api/v1/me/notifications/{sk}/read` | authenticated | CU-10 | `sk` URL-encoded (it contains `#` and `:`), at most 100 characters; conditional update on the caller's own key, 404 for an unknown `sk` |
| `GET /api/v1/me/door-events` | authenticated | CU-11 | Events where the caller is assigned door staff; repeats the pending `door_access` sync (F6) |
| `GET /api/v1/health` · `GET /api/v1/health/ready` | none | — | Liveness; readiness checks DB, Redis, RabbitMQ (one probe at a time, outcome reused for 5 s, so the request rate never becomes the probe rate); no version or dependency details in the body. No rate limit. In `aws` they answer only to the container healthcheck (loopback socket peer), without `X-Origin-Verify`; any other peer passes the origin check first and then gets 404 `not_found` (S-01) |
| `POST /checkin` | Cognito JWT + `door_access` | CU-11 | API Gateway → Lambda, see F4 |
| `POST /api/v1/dev/checkin` | dev token, `local` only | CU-11 | Local shim that invokes the `checkin` handler module against DynamoDB Local; not registered in `aws` |
| `POST /api/v1/graphql` | public | CU-13 | Iteration 2 |

No Lambda calls back into the API: everything a Lambda needs travels in its event.

## Authentication and authorisation

- `get_current_user` uses the `TokenVerifier` port, which returns a `Principal` (`issuer`, `subject`,
  `email`, `email_verified`, `groups`), and then resolves or provisions the caller as in F0
  (`04-flows.md`). Everything after it works with `users.id` (UUIDv7); the token's `sub` never leaves
  the authentication dependency except as `users.auth_subject` (S-28, ADR 0010).
  - `DevTokenVerifier` (local): HS256 with `jwt_dev_secret` (at least 32 characters, RFC 7518 §3.2; required by the local API, held by no other process, refused in `aws`); claims `iss = "urn:ticketlab:dev"`,
    `sub`, `token_use = "access"`, `client_id = "ticketlab-dev"`, `email`, `email_verified = true`,
    `cognito:groups`, `iat`, `exp = iat + 15 min`: the same claim names as a Cognito access token after
    `pre_token`.
  - Local `sub`: `dev_subject(email)` in `app/adapters/local/dev_tokens.py` returns
    `str(uuid.uuid5(DEV_SUBJECT_NAMESPACE, email))`, with the email lower-cased and NFC-normalised (the
    same normalisation as `event_staff`, not the S-22 canonical form, so `ana@` and `a.na+2@` get
    different `sub` values; the second is then refused at provisioning with 403 `identity_conflict`
    because both share one `identity_hash`, which is what `pre_signup` does in Cognito). `DEV_SUBJECT_NAMESPACE = UUID("e0386be3-c7a8-4ec5-8317-40516bbe7725")`
    is a fixed random namespace used for nothing else (RFC 9562 §6.6). The same email always gets the
    same `sub`, across restarts and database resets, without reading the database. It is never the
    email itself, never `new_id()` or `uuid4()` (a new identity on every login), and the endpoint
    never accepts a `sub` from the client. It is the only `uuid5` call in the repository.
  - `CognitoTokenVerifier` (aws): fetches and caches the User Pool JWKS, `algorithms=["RS256"]`,
    validates `iss`, `token_use == "access"`, `client_id` and `exp`, and requires the `email` claim and
    `email_verified` equal to boolean `true`, both added by the `pre_token` Lambda.
  - `sub` is an opaque, case-sensitive string (RFC 7519 §4.1.2; OpenID Connect Core §2 limits it to 255
    ASCII characters). It is stored as text, never parsed as a UUID: Cognito's format is its own and may
    not be a valid RFC 9562 UUID (`197e34f8-a0a1-7004-43ff-98fa5e2a412d` has version nibble 7 and a
    non-RFC variant). Contract tests over both verifiers include that Cognito-style value and a
    non-UUID `sub`, and a `sub` longer than 255 characters is rejected as `unauthenticated`.
- Every authenticated user is a buyer. `require_role("organizer")` checks `cognito:groups`; the group
  is granted only by `scripts/grant_organizer.py` run by an administrator.
- Door staff is checked against `door_access`, never against a group.
- Checks run as a chain (Chain of Responsibility): request id → `X-Origin-Verify` → client address →
  `Host` → body guard (pure ASGI middlewares), then IP bucket → authentication → identity bucket →
  role (`require_caller(policy, role)` in `app/api/deps.py`) → ownership (in the service, which knows
  the resource). Each one stops the request on failure. The IP bucket runs before authentication, so
  requests with bad tokens are limited too; the identity bucket needs the resolved caller.
- Refusals that come **before** the IP bucket, in order. This is the complete list; they spend no
  budget, read no data and are bounded by the 64 KB body limit and API Gateway throttling. Anything
  else, field validation (422) included, comes after it (`test_s05_before_the_ip_bucket.py`):
  1. `X-Origin-Verify` missing or wrong, `aws` only: 403 `forbidden`.
  2. A health route from a peer that is not loopback, `aws` only: 404 `not_found`.
  3. `Host` not trusted: 400 `malformed_request`.
  4. Body over 64 KB: 413 `payload_too_large`.
  5. Body that is not `application/json`: 415 `unsupported_media_type`.
  6. Unknown route: 404 `not_found`; known route with another method: 405 `method_not_allowed`.
  7. Malformed JSON, on routes that take a body: 400 `malformed_request`. FastAPI parses the body
     before it runs any dependency (accepted 2026-12-27: the only cost is parsing up to 64 KB).
  8. No usable `CloudFront-Viewer-Address`, `aws` only: 403 `forbidden`, because the bucket has no key.

  The list covers HTTP requests that reach the application. Before that, uvicorn itself answers a
  plain-text 400 to bytes it cannot parse as HTTP (for example a bad `Content-Length`) and an empty
  403 to a WebSocket upgrade (there are no WebSocket routes); neither has an access line or an
  `X-Request-ID`. A client that leaves while sending its body gets no answer (access line 499).
- The frontend uses Cognito Managed Login with Authorization Code + PKCE (RFC 9700) and requests
  only the `openid email` scopes; access tokens last 15 minutes. Logout revokes the refresh token at
  `/oauth2/revoke` and then redirects to the Managed Login `/logout` endpoint (F0 step 9).
  `GlobalSignOut` is not used: it needs the `aws.cognito.signin.user.admin` scope, which would also let
  a user change their own email through the Cognito API (S-28).
- Session JWTs and QR JWTs are different systems with different keys, algorithms and `typ`; never mix them.

## Hardening (see `11-security.md`)

- `OriginVerifyMiddleware` (pure ASGI, inside `RequestContextMiddleware`) rejects requests without a
  valid `X-Origin-Verify` in `aws` with 403 `forbidden` and audits `origin.rejected` (S-01). The value
  is compared with every accepted one in constant time; a repeated header is refused.
- `trusted_hosts` accepts exact host names only; the API refuses to start in `aws` without the API
  Gateway host or without `origin_verify_secret`.
- `TrustedHostMiddleware` with the API Gateway host, `api` (internal calls, F2) and `localhost`
  (container healthcheck); no `CORSMiddleware`. CloudFront sends the API Gateway host to its origin
  (managed origin request policy `AllViewerExceptHostHeader`); the `Host` actually seen behind the VPC
  link is confirmed on Day 9 (verification V-02 in `09-roadmap.md`), and the list is adjusted if it
  differs (never `*`). It is our own class, not Starlette's, so an unknown host answers 400
  `malformed_request` as problem details.
- `X-Origin-Verify` is required in `aws` on every route. The only exemption is the two health routes
  when the socket peer is loopback. The peer is the real one: uvicorn runs with `--no-proxy-headers`
  and no forwarded header is read, so `X-Forwarded-For: 127.0.0.1` changes nothing (S-01). Internal
  callers (the fake gateway task) send it too.
- No trailing-slash redirects (`redirect_slashes=False`): the `Location` would carry the API Gateway
  host over `http://`. Such a path answers 404 `not_found`.
- `docs_url=None`, `redoc_url=None`, `openapi_url=None` in `aws` (S-15).
- Every request and response model is a Pydantic model with `model_config = ConfigDict(extra="forbid")`
  for requests and an explicit `response_model`; separate models per operation (S-09).
- Strings, lists and numbers are bounded (`max_length`, `max_items`, `ge`/`le`).
- Client IP for rate limiting comes from `CloudFront-Viewer-Address` (`<ip>:<port>`, IPv6 in brackets
  or not; parse with `ipaddress`). In `aws` a request to a rate-limited route without a parseable
  header is rejected (403 `forbidden`, fail closed; `authz.denied` with reason `client_address_missing`); in `local` the socket peer address is used. From
  iteration 2, risk signals use `CloudFront-Viewer-ASN` and `CloudFront-Viewer-JA4-Fingerprint`
  (`12-bot-defense.md`).

## Rate limits (GCRA, independent buckets, S-05)

| Routes | Policy | Per identity | Per IP |
| --- | --- | --- | --- |
| `POST /reservations` | `reserve` | 5/min | 20/min |
| Other authenticated `POST`, `PUT`, `PATCH`, `DELETE` | `write` | 30/min | 60/min |
| Authenticated `GET` | `read` | 120/min | 240/min |
| Public `GET` (search, event detail) | `public_read` | — | 120/min |
| `PUT /organizer/events/{id}/door-staff` | `door_staff` | 30/hour per organizer | 60/hour |
| `POST /me/identity-verification` (iteration 2) | `identity_verification` | 3/day | 60/min |
| `GET /events/{id}/queue/me` (iteration 2) | `queue_status` | 6/min | 240/min |
| `POST /auth/dev-token` (`local`) | `dev_token` | — | 30/min |
| Webhooks (payments; identity from iteration 2), health | — | none (HMAC or exempt) | none |

- A row is one named policy (`RateLimitPolicy` in `app/infrastructure/rate_limit.py`), and all its
  routes share one budget: `write` is 30 per minute over every route of its row together, not 30 each.
- Keys: `rl:id:{identity_hash}:{policy}` and `rl:ip:{ip_hash}:{policy}` (`05-async.md`), always two
  separate buckets. Only the keyed `ip_hash` reaches Redis, never the raw IP. IPv6 clients
  share one bucket per /64 network, because one customer can use every address in it; IPv4 is per
  address (`14-logging.md`, "Client network").
- The burst equals the limit: an idle caller can send the whole limit at once and then one request
  per `period / limit`. Its first window can therefore reach almost twice the limit (30 at once plus
  about 30 refilled in the next minute); the sustained rate is the limit.
- A request refused by a bucket costs nothing and answers 429 with the exact wait in `Retry-After`. Redis
  unreachable answers 503 (S-27).

## Error format

Problem details (RFC 9457, `application/problem+json`) with a stable `code` and the `request_id`.
The exception hierarchy, the full code catalogue (API and `/checkin`), headers, fail-closed rules and
how each error is logged are in `15-errors.md`; that file is the source of truth for codes.

```json
{
  "type": "https://ticketlab.dev/errors/stock_unavailable",
  "title": "Not enough tickets available",
  "status": 409,
  "code": "stock_unavailable",
  "request_id": "019a4b7e-6c1d-7f3a-9b2e-5d8c4a1f0e77"
}
```

Unhandled exceptions answer 500 `internal_error` with only `type`, `title`, `status`, `code` and
`request_id`; the redacted stack trace goes to the logs (`14-logging.md`).

## Conventions

- JSON in `snake_case`. Money as integer `*_cents` plus `currency: "ARS"`. Datetimes in ISO 8601 UTC.
- Pagination: `page` (1-based, ≤ 50, default 1) and `page_size` (≤ 50, default 20); responses carry `items`, `page`, `total`.
- Poster URLs are relative (`/` + `poster_key`, served by CloudFront under `/posters/*`, F7).
- Every response, including errors, includes `X-Request-ID` (generated by the API, never taken from the client) for log correlation (`14-logging.md`).
- Never return `jti`, `raw_payload`, presigned upload policies after use, other users' emails, or
  `auth_issuer` / `auth_subject` of anyone. From iteration 2, never return a DNI, `dni_hash` or a
  verification `reason`; `dni_suffix` only to its owner.

## GraphQL (iteration 2)

Strawberry mounted at `/api/v1/graphql`, read-only, public fields only. Query
`events(city: String, from: DateTime, to: DateTime): [Event!]!` with nested `ticketTypes`. DataLoaders
avoid N+1; query depth ≤ 4, cost limit, alias limit, introspection disabled in `aws` (S-19).
