# 12 · Bot defense and anti-scalping

Goal: make every extra ticket cost an attacker something scarce (queue time, a verified identity,
a payment method) rather than trying to detect bots perfectly. Controls S-21..S-25, S-29 and S-30
in `11-security.md`.

## Scope

| Control | Delivered in | Reason |
| --- | --- | --- |
| S-22 One identity per person; limits per identity and payment method | MVP (Days 2, 3, 4, 8) | The control against multiple accounts |
| S-23 Abandonment penalty | MVP (Day 3C) | One Redis counter in an existing task |
| GCRA rate limits per IP and per identity | MVP (script and general policies on Day 2, `reserve` on Day 3B) | Replaces the fixed-window limits |
| S-21 Virtual waiting room: pre-queue lottery and identity cutoff | Iteration 2 (CU-17) | Largest block: backend, frontend and tests |
| S-29 One verified DNI per account | Iteration 2 (CU-18) | Prerequisite of the queue's identity cutoff; simulated provider |
| S-30 Draw integrity | Iteration 2 (CU-17) | Part of the waiting room |
| S-24 Risk score | Iteration 2 | Its strongest signals come from the queue |
| S-25 Turnstile | Iteration 2 | Required on queue join and on high risk |

In the MVP, `queue_enabled` stays `false` for every event and the reservation chain adds only
`AbandonmentGuard`. From iteration 2 the queue is on by default for events with `on_sale_at` (S-21). Build the MVP so the iteration 2 handlers plug into the chain without changes.

## Threat definitions

| Threat | Source | Meaning in TicketLab |
| --- | --- | --- |
| OAT-005 Scalping | OWASP Automated Threats | Scripts buy limited tickets faster than humans at on-sale time |
| OAT-021 Denial of Inventory | OWASP Automated Threats | Holding tickets in reservations that are never paid |
| OAT-019 Account Creation | OWASP Automated Threats | Mass sign-ups to multiply per-account limits |
| Sybil attack | Douceur, 2002 | One person controls many identities; without a central identity authority it can only be made costly, never prevented |
| API6:2023 | OWASP API Security Top 10 | Ticket purchase is a sensitive business flow |

Purchase limits must be published and enforced by the system (the US BOTS Act of 2016 makes
circumventing such controls unlawful; it is the reference model, not a jurisdiction claim).

## Controls

### S-21 Virtual waiting room (iteration 2; events with `queue_enabled = true`)

- Event fields: `on_sale_at`, `queue_enabled`, `admission_rate_per_min` (default 60), `prequeue_minutes`
  (default 30), `identity_lead_hours` (default 24) and `queue_drawn_at` (written by the draw).
- On by default from iteration 2: `POST /api/v1/events` sets `queue_enabled = true` when `on_sale_at`
  is set, unless the organizer sends `queue_enabled: false`. The column default stays `false`, and in
  the MVP the flag is always `false`. `queue_enabled = true` requires `on_sale_at` (422
  `validation_error`): without it the identity cutoff would fall before publication.
- Identity cutoff: `identity_cutoff_at = on_sale_at - identity_lead_hours`. Create and update answer
  422 `validation_error` when the cutoff is not in the future; publishing answers 422
  `event_not_publishable` (reason `identity_cutoff_passed`) when it has passed. Like `on_sale_at`,
  `identity_lead_hours` cannot change once the event is published. The event page and the
  `identity_verified_too_late` error show the cutoff. The organizer may raise the lead time above 24 hours.
- `POST /api/v1/events/{id}/queue` requires: an authenticated user whose DNI was verified (CU-18,
  S-29) no later than the cutoff (`users.identity_verified_at <= identity_cutoff_at`), a valid
  Turnstile token (S-25), `now >= on_sale_at - prequeue_minutes`, and an event that is not sold out.
  The cutoff is measured from DNI verification, never from `users.created_at`: an account can be
  created in bulk and left to age (OWASP OAT-019, "Create multiple accounts for subsequent misuse"),
  so its age proves nothing (ADR 0014). The model is Ticketmaster Verified Fan, whose registration
  closes days before the on-sale.
- Pre-queue lottery (S-30, ADR 0013): nobody has a position before the draw. Everyone who joins
  before `on_sale_at` is drawn in one random order at `on_sale_at`; anyone who joins from `on_sale_at`
  on goes behind every drawn member, in arrival order. PostgreSQL (`queue_entries`) is the source of
  truth; the Redis sorted set is a cache rebuilt from it. Mechanics: F8 in `04-flows.md` and `05-async.md`.
- One entry per identity: `queue_entries` is unique per (`event_id`, `identity_hash`); joining twice
  changes nothing. `POST /queue` answers 202 `{status, opens_at}` and never a position.
- Admission is computed from the draw, not scheduled:
  `admitted = floor((now - queue_drawn_at) / 60 s * admission_rate_per_min)`. The caller is admitted
  when `ZRANK < admitted`.
- `GET /api/v1/events/{id}/queue/me` returns `{status, position?, retry_after_s, admission_token?, reservation_id?, sold_out}`
  with `status` in `waiting_for_draw`, `drawing`, `queued`, `admitted`, `admission_used`,
  `admission_expired`; `position` appears only from `queued`. `retry_after_s` is 10–20 s with jitter. Rate limited per identity.
- Admission token: JWT HS256 signed with `admission_secret` (backend only verifies it), claims
  `typ="tl-admission+jwt"`, `sub` (`users.id`), `idh` (identity hash), `evt`, `jti`, `iat`,
  `exp = iat + 10 min`. Its state lives in PostgreSQL, so it survives a Redis restart: it is issued
  at most once per queue entry by an `UPDATE ... WHERE admission_jti IS NULL` that stores
  `queue_entries.admission_jti` and `admission_issued_at`, and the token is rebuilt from that row
  (`jti = admission_jti`, `iat = admission_issued_at`), so polling again returns the same token and
  a lost response never burns the turn (F8 step 7). `iat` also feeds the risk signal "reservation
  < 1 s after admission" (S-24).
- `POST /api/v1/reservations` for queued events requires `X-Admission-Token`: valid signature and
  `typ`, `sub` equal to the caller's `users.id`, `evt` equal to the event, unexpired, `jti` equal to
  the caller's `queue_entries.admission_jti` and carried by no reservation yet. The reservation
  stores the `jti` in `reservations.admission_jti` in the transaction that creates it; the unique
  index `uq_reservations_admission_jti` makes each token single use even under concurrent requests,
  and a reservation that fails for another reason (no stock, limits) rolls back and leaves the token
  usable until it expires. Missing, foreign, expired or reused tokens → 403 `admission_required`.
- Rejoin, only when the token expired and no reservation carries its `jti`: the rejoin resets
  `admission_jti` and `admission_issued_at` in the same transaction that moves the entry to the
  back, so one new token can be issued when its turn comes again; the old token stays rejected.
  There is no cap on rejoins, since going to the back is the cost. A used token whose reservation
  later expired or was cancelled does not allow a rejoin: the identity had its turn, the
  abandonment penalty (S-23) covers that case, and allowing it would make "reserve and let it
  expire" a free way back into the queue.
- `/queue/me` after admission: `admitted` with the token while it is valid and unused;
  `admission_used` once a reservation carries it (with `reservation_id` while that reservation is
  `HELD`, otherwise no token and the turn is over); `admission_expired` when it expired unused,
  which allows the rejoin.
- The identity guards apply only to queued events; reservations for other events keep the MVP chain.

### S-22 One identity per person, as far as possible (MVP)

- Cognito **pre sign-up Lambda** (`lambdas/pre_signup/`):
  - canonical email = lower-case, NFC, strip `+tag` from the local part, remove dots for `gmail.com`/`googlemail.com` (and map `googlemail.com` to `gmail.com`);
  - reject domains in `lambdas/pre_signup/disposable_domains.txt` (pinned list);
  - `identity_hash = HMAC-SHA256(identity_pepper, canonical_email)` (`identity_pepper` from `ticketlab/edge`);
  - `GetItem identities`: if the identity exists, raise → Cognito rejects the sign-up with a generic message. `pre_signup` never writes.
- Cognito **post confirmation Lambda** (`lambdas/post_confirmation/`, trigger source `PostConfirmation_ConfirmSignUp`):
  recomputes the hash and writes `PutItem identities` with `attribute_not_exists(identity_hash)`. A
  conditional failure (two variants of one email confirmed in a race) is logged as
  `identity.duplicate_confirmed` and the event is returned unchanged: the API's unique
  (`auth_issuer`, `identity_hash`) refuses the second account at provisioning (403 `identity_conflict`, F0).
- Why write at confirmation: if `pre_signup` wrote the item, anyone could sign up with a victim's email
  (or a `+tag` variant of it), never verify it, and lock the real owner out for good.
- `users.identity_hash` and `users.created_at` are stored when the caller is provisioned (F0 in `04-flows.md`), from the access token's `email` claim added by the `pre_token` Lambda; the API recomputes the hash with the same pepper and never changes it afterwards, so an email change cannot reset the purchase limit (S-28).
- Purchase limit of 6 per event counts by `identity_hash`: units in `HELD` plus `CONFIRMED` reservations of every account with that hash, computed in PostgreSQL under an advisory lock per (event, identity) (F1), not by account and not by a Redis counter.
- Payment method limit: the gateway webhook carries `payment_fingerprint` (opaque, provider-generated).
  `process_payment` refunds the payment (audit `payment.limit_exceeded`) when the units of confirmed
  reservations for (event, fingerprint) plus this one would exceed 6, under an advisory lock per
  (event, fingerprint) (F2). The fake gateway offers four named test cards (`visa_ok_1`, `visa_ok_2`,
  `master_ok_1`, `master_ok_2`; any of them can approve or reject) and derives the fingerprint as
  `HMAC-SHA256(identity_pepper, test_card)`. **No real card data is ever collected.**
- Tickets are bound to the holder's account and cannot be transferred in the MVP (business rule 14).

### S-23 Abandonment penalty (MVP)

- `expire_reservation` and a buyer cancellation (`DELETE /reservations/{id}`) increment
  `abandon:{event_id}:{identity_hash}` and reset its TTL to 30 minutes, in one Lua script. Counting cancellations closes
  the loophole of holding for 9 minutes and cancelling just before expiry.
- With a value ≥ 2, `POST /reservations` for that event answers 429 `reservation_cooldown` with `Retry-After` until the key expires (`15-errors.md`).
  The seconds are rounded up: the key still blocks during its last one.
- `AbandonmentGuard` runs after the `Idempotency-Key` lookup, so a replay is never blocked, and fails closed: with Redis
  down the answer is 503 (S-27). `ReserveTickets` receives it in a list of guards, where iteration 2 adds its own.
- A cancellation and an expiry of the same hold count once. A Redis restart clears the counters (accepted, `11-security.md`).

### S-24 Risk score with graduated response (iteration 2)

`RiskPolicy` (Strategy) computes a score per request on `POST /queue` and `POST /reservations`:

| Signal | Source | Points |
| --- | --- | --- |
| Hosting/datacenter ASN | `CloudFront-Viewer-ASN` vs. `settings.datacenter_asns` (e.g. 16509, 14618, 15169, 396982, 8075, 14061, 16276, 24940) | 2 |
| > 3 identities with the same JA4 + IP in 10 min | `CloudFront-Viewer-JA4-Fingerprint` + `CloudFront-Viewer-Address`, counted in `risk:ja4ip:{sha256}` (HyperLogLog, TTL 10 min); the IP takes the same network form as `ip_hash` (IPv4 address, or IPv6 /64; `14-logging.md`, "Client network") | 2 |
| Reservation < 1 s after admission token issue | `iat` of the admission token | 2 |
| One previous abandonment in this event | `abandon:*` | 1 |

Responses: score ≥ 2 → require a fresh Turnstile token (`X-Human-Token`), otherwise 403
`human_verification_required`; score ≥ 5 → 429 for 15 minutes on that action for that identity.
Every decision is logged with the audit schema (signals, score, outcome; IP and JA4 only as hashes).
No automatic permanent blocks. Locally, missing CloudFront headers contribute 0 points.

### S-25 Human verification as a step-up (iteration 2)

- Cloudflare Turnstile, free plan, managed mode. Required on `POST /queue` and when `RiskPolicy` asks.
- Server-side validation only: `POST https://challenges.cloudflare.com/turnstile/v0/siteverify` with
  `secret`, `response`, `remoteip`, `idempotency_key`; check `success`, `hostname` and `action`.
  Tokens are single-use and valid 300 s.
- Port `HumanVerifier`: `TurnstileVerifier` (Adapter) in `aws`; `AlwaysPassVerifier` only in `local`
  and tests. `AwsInfrastructure` must never register `AlwaysPassVerifier`.
- CSP additions: `script-src https://challenges.cloudflare.com`, `frame-src https://challenges.cloudflare.com`.
- Accessibility: managed mode is mostly invisible; if verification fails, the UI explains how to retry.

### S-29 One verified national ID (DNI) per account (iteration 2, CU-18)

- Port `IdentityVerifier` (`02-architecture.md`): `start_verification(user_id, dni) -> VerificationSession`
  (`{verification_id, redirect_url}`). The only adapter is `FakeIdentityVerifier`, a simulated provider
  built exactly like the fake payment gateway: its `/fake-kyc` router exists only with
  `fake_kyc_enabled`, which may be on in `aws` for the demo (logged at startup, accepted risk in
  `11-security.md`). A real provider is a future adapter behind the same port; the webhook's
  anti-corruption layer keeps its payload out of the domain (`IdentityResult`). Flow: F9 in `04-flows.md`.
- Input: the DNI is normalised to digits only (dots and spaces removed) and must have 7 or 8 digits
  (bounded Pydantic field; 422 `validation_error` otherwise).
- Storage: never the DNI in clear. `users.dni_hash = HMAC-SHA256(dni_pepper, normalised_dni)` and
  `users.dni_suffix` (last 3 digits, printed masked on tickets). A plain SHA-256 is not enough: there
  are only about 50 million possible DNI values, so anyone holding the hashes could hash every value
  and reverse them all in minutes. The keyed hash needs `dni_pepper`, which lives in `ticketlab/app`
  (EC2 only, never a Lambda), apart from `identity_pepper` and from the payment webhook secret
  (`08-aws.md`). The pepper cannot rotate without every user verifying again, because the hash is the
  uniqueness key; a leaked pepper means re-verification.
- One account per DNI: `users.dni_hash` is unique (`uq_users_dni_hash`). If the DNI is already bound
  to another user, the verification ends `REJECTED` with internal reason `dni_already_bound`, audited
  as `identity.verification_rejected`; the user sees the same generic rejection as for any other
  reason, so the endpoint cannot be used to learn whether a DNI is registered. The unique index is the
  final barrier when two approvals of one DNI race.
- Immutable once approved: `dni_hash`, `dni_suffix` and `identity_verified_at` never change; starting
  again answers 409 `identity_already_verified`. Correcting a wrong binding is an administrator task
  and out of scope.
- One verification at a time: starting while one is `PENDING` answers 409
  `identity_verification_pending`. Rate limit: 3 starts per day per identity.
- Webhook `POST /api/v1/webhooks/identity`: timestamp + HMAC exactly like the payment webhook (S-03),
  with its own `kyc_webhook_hmac_secrets` (two values during rotation), 300 s tolerance,
  constant-time compare and one 401 `invalid_signature`; answered 202 and processed by
  `process_identity_result`, idempotent by `provider_ref`. The browser never reports a result: only
  the signed webhook changes state.
- Purchase limit unchanged: still 6 per `identity_hash`, computed under the advisory lock (S-22).
  That is enough because each canonical email is bound to one account (S-22) and each DNI to one
  account (this control); for queued events, where every buyer has a verified DNI, one
  `identity_hash` stands for one verified person, and a second account needs both a second email and
  a second DNI.
- Tickets: from iteration 2 the PDF prints the holder's email and, only when the holder has verified
  their DNI, the masked DNI `**.***.123` (from `dni_suffix`; the fixed mask also hides the length). The
  QR still carries no personal data (S-14); comparing the DNI with an ID document at the door stays a
  manual venue procedure.

### S-30 Draw integrity (iteration 2, CU-17)

- One draw per event: the draw takes the event's waiting-room advisory lock in exclusive mode and
  re-checks `queue_drawn_at IS NULL` under `FOR NO KEY UPDATE`; a concurrent second run waits, finds
  the event drawn and does nothing.
- Frozen by time: the draw covers exactly the identities whose `joined_at < on_sale_at`. `joined_at`
  comes from the database clock (`clock_timestamp()`), read after the join holds the same lock in
  shared mode; the draw runs at READ COMMITTED and reads `queue_entries` in a statement after its
  lock. No entry dated before `on_sale_at` can therefore commit after the draw has read the table, and
  nothing can be added between the read and the write (F8).
- No position before the draw: no response carries `position` before `queued`, so nothing about the
  order leaks early and rejoining before the draw cannot re-roll it.
- CSPRNG: the shuffle is `secrets.SystemRandom().shuffle()` in Python; never the `random` module and
  never Lua `math.random`.
- Positions are persisted: `queue_entries.position` and `events.queue_drawn_at` are written in one
  transaction, and every Redis score is derived from `queue_entries`, so a Redis restart never changes
  anyone's place.
- Late joiners rank behind every drawn member by construction: their score starts at
  `LATE_BASE = 10**12`, above any possible draw size.
- Later improvement (not scheduled): a verifiable draw with commit-reveal of the shuffle seed
  (`09-roadmap.md`).

## Rate limiting upgrade (MVP)

Fixed windows are replaced by GCRA (token bucket) implemented as one Lua script, with independent
buckets per IP and per identity (never one combined key), as the OWASP Bot Management cheat sheet
recommends. Limits: reservations 5/min per identity and 20/min per IP; queue status 6/min per identity;
from iteration 2, DNI verification starts 3/day per identity (S-29).

## Patterns

- Chain of Responsibility: for queued events, `POST /queue` and `POST /reservations` run
  `IdentityLevelGuard → IdentityCutoffGuard → AdmissionGuard → AbandonmentGuard → RiskGuard (→ HumanChallenge)`
  (`POST /queue` skips `AdmissionGuard` and `AbandonmentGuard`, which only make sense for a
  reservation). `IdentityLevelGuard` requires a verified DNI (403 `identity_verification_required`);
  `IdentityCutoffGuard` requires it verified by the cutoff (403 `identity_verified_too_late`). Other
  events keep the MVP chain. A factory builds the chain per route.
- Strategy: `RiskPolicy` (`DefaultRiskPolicy`, `StrictOnSaleRiskPolicy` for queued events), `HumanVerifier`.
- Adapter: `TurnstileVerifier` over `siteverify`; `FakeIdentityVerifier` behind the `IdentityVerifier`
  port, with an anti-corruption layer that turns the identity webhook into `IdentityResult` (S-29).
- Abstract Factory: supplies the verifier per runtime.
- Rejected: a protection Proxy around `ReserveTickets` (would duplicate the existing chain).

## Options considered (Free plan)

| Option | Free-plan impact | Decision |
| --- | --- | --- |
| Cloudflare Turnstile | None (free plan, unlimited verifications, no Cloudflare proxy needed) | Chosen |
| AWS WAF CAPTCHA | Credits: web ACL USD 5 + rule USD 1 per month + USD 0.40 per 1,000 attempts | Rejected |
| AWS WAF Bot Control | Credits: USD 10 per month on top | Rejected |
| Virtual Waiting Room on AWS | Deploys ElastiCache and NAT Gateway | Rejected; own Redis queue |
| Cognito Plus threat protection | No free tier | Rejected |
| SMS verification | Paid messages | Rejected |
| Browser fingerprinting | Privacy cost | Rejected; passive CloudFront signals only |
| Self-hosted proof of work | None | Optional later; raises cost but does not prove a human |
| Third-party identity verification (KYC) now | Outside AWS, paid per check, and real identity documents to protect | Rejected for now; simulated provider behind the `IdentityVerifier` port (S-29, ADR 0014) |
| Account age measured from `users.created_at` | None | Rejected: accounts can be created in bulk and left to age (OAT-019); the cutoff counts from DNI verification (ADR 0014) |

## Limits

Real people with real, distinct identities and cards (human farms) cannot be stopped, only made
expensive. Business control: tickets bound to the holder's account with no transfer feature; an ID
check against the email (and, from iteration 2, the masked DNI) printed on the PDF is a manual
venue procedure, not automated (`11-security.md`). In the simulation, the DNI check proves nothing
about a real person: the buyer approves their own verification, as with the fake gateway.
