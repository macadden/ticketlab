# 12 · Bot defense and anti-scalping

Goal: make every extra ticket cost an attacker something scarce (queue time, a verified identity,
a payment method) rather than trying to detect bots perfectly. Controls S-21..S-25 in
`11-security.md`.

## Scope

| Control | Delivered in | Reason |
| --- | --- | --- |
| S-22 One identity per person; limits per identity and payment method | MVP (Days 2, 3, 4, 8) | The control against multiple accounts |
| S-23 Abandonment penalty | MVP (Day 3) | One Redis counter in an existing task |
| GCRA rate limits per IP and per identity | MVP (Day 3) | Replaces the fixed-window limits |
| S-21 Virtual waiting room, including the account-age rule | Iteration 2 (CU-17) | Largest block: backend, frontend and tests |
| S-24 Risk score | Iteration 2 | Its strongest signals come from the queue |
| S-25 Turnstile | Iteration 2 | Required on queue join and on high risk |

In the MVP, `queue_enabled` stays `false` for every event and the reservation chain adds only
`AbandonmentGuard`. Build the MVP so the iteration 2 handlers plug into the chain without changes.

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

- Event fields: `on_sale_at`, `queue_enabled`, `admission_rate_per_min` (default 60), `prequeue_minutes` (default 30), `min_account_age_hours` (default 24).
- `POST /api/v1/events/{id}/queue` requires: authenticated user, account age ≥ `min_account_age_hours`
  (`users.created_at`), a valid Turnstile token, `now >= on_sale_at - prequeue_minutes`, event not sold out.
- One entry per identity: `ZADD NX wr:{event_id}:queue <score> <identity_hash>`.
  - Joined before `on_sale_at`: score = `secrets.randbelow(10**9) / 10**9` (random lottery in `[0, 1)`).
  - Joined after: score = `1 + epoch_ms` (arrival order, always behind the lottery).
- Admission is computed, not scheduled: `admitted = max(0, floor((now - on_sale_at) / 60 s * admission_rate_per_min))`.
  The caller is admitted when `ZRANK < admitted`.
- `GET /api/v1/events/{id}/queue/me` returns `{position, admitted, retry_after_s}` (10–20 s with jitter)
  and, once admitted, an admission token. Rate limited per identity.
- Admission token: JWT HS256 signed with `admission_secret` (backend only verifies it), claims
  `typ="tl-admission+jwt"`, `sub` (`users.id`), `idh` (identity hash), `evt`, `jti`, `exp = now + 10 min`. Issued at most
  once per identity per event (`SET NX wr:{event_id}:issued:{identity_hash}`).
- `POST /api/v1/reservations` for queued events requires `X-Admission-Token`; the token must match
  the caller's `users.id` (`sub`) and `evt`, be unexpired, and be consumed with `SET NX wr:{event_id}:used:{jti} EX 900`.
  Missing, foreign or reused tokens → 403 `admission_required`.
- An admitted identity whose token expired unused may rejoin at the back of the queue.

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
  `abandon:{event_id}:{identity_hash}` and reset its TTL to 30 minutes. Counting cancellations closes
  the loophole of holding for 9 minutes and cancelling just before expiry.
- With a value ≥ 2, `POST /reservations` for that event answers 429 `reservation_cooldown` with `Retry-After` until the key expires (`15-errors.md`).

### S-24 Risk score with graduated response (iteration 2)

`RiskPolicy` (Strategy) computes a score per request on `POST /queue` and `POST /reservations`:

| Signal | Source | Points |
| --- | --- | --- |
| Hosting/datacenter ASN | `CloudFront-Viewer-ASN` vs. `settings.datacenter_asns` (e.g. 16509, 14618, 15169, 396982, 8075, 14061, 16276, 24940) | 2 |
| > 3 identities with the same JA4 + IP in 10 min | `CloudFront-Viewer-JA4-Fingerprint` + `CloudFront-Viewer-Address`, counted in `risk:ja4ip:{sha256}` (HyperLogLog, TTL 10 min) | 2 |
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

## Rate limiting upgrade (MVP)

Fixed windows are replaced by GCRA (token bucket) implemented as one Lua script, with independent
buckets per IP and per identity (never one combined key), as the OWASP Bot Management cheat sheet
recommends. Limits: reservations 5/min per identity and 20/min per IP; queue status 6/min per identity.

## Patterns

- Chain of Responsibility: new handlers on `POST /queue` and `POST /reservations`:
  `AccountAgeGuard → AdmissionGuard → AbandonmentGuard → RiskGuard (→ HumanChallenge)`. A factory
  builds the chain per route.
- Strategy: `RiskPolicy` (`DefaultRiskPolicy`, `StrictOnSaleRiskPolicy` for queued events), `HumanVerifier`.
- Adapter: `TurnstileVerifier` over `siteverify`.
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

## Limits

Real people with real, distinct identities and cards (human farms) cannot be stopped, only made
expensive. Business control: tickets bound to the holder's account with no transfer feature; an ID
check against the email printed on the PDF is a manual venue procedure, not automated (`11-security.md`).
