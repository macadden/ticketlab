# 0010 · Internal user ids and (issuer, subject) binding

- Status: accepted
- Date: 2026-10-23

## Context

`users.id` was the Cognito `sub`, so the identity provider's identifier was the primary key and the
foreign key of every user reference, and the DynamoDB key for door access and notifications. AWS
documents that Cognito generates `sub` in its own format, which may not be a valid RFC 9562 UUID and
should not be strictly validated, and that migrating users to another user pool or region produces new
`sub` values. OpenID Connect Core §2 defines `sub` as unique and never reassigned only within its
issuer. The local dev token also needed a `sub`. Separately, Cognito access tokens carry no `email`
claim, yet the API must store the email and its `identity_hash` (S-22), and `GlobalSignOut` requires
the `aws.cognito.signin.user.admin` scope, which also lets users change their own email through the
Cognito API.

## Decision

`users.id` is a UUIDv7 from `new_id()` like every other key. The token's `iss` and `sub` are stored as
opaque text in `users.auth_issuer` and `users.auth_subject` (unique pair) and only resolve the caller
(F0 in `04-flows.md`). Accounts are never linked by email. The `pre_token` Cognito trigger (event
`V2_0`) adds `email` and `email_verified` to access tokens; the app client allows only `openid email`;
logout uses `/oauth2/revoke` and `/logout`. Locally, `sub = uuid5(DEV_SUBJECT_NAMESPACE, email)`.
DynamoDB `door_access` is keyed by the staff member's `auth_subject` (the only identity the `checkin`
Lambda sees) and carries `staff_id`; `notifications` and `checkins.staff_id` use `users.id`.

## Alternatives considered

- Keep `users.id = sub` as `uuid` — works with today's Cognito values, but ties every key to the
  provider's format and to one user pool, and needs an exception to the UUIDv7 rule.
- Key `door_access` by `users.id` — the `checkin` Lambda would need PostgreSQL or an extra lookup
  table to translate `sub`, which breaks "check-in works with EC2 down".
- Read the email from the `userInfo` endpoint on first sign-in — a network call to Cognito on the
  login path and a second port; the trigger keeps one contract (`Principal`) for both verifiers.
- Use the ID token as the API bearer — AWS recommends access tokens for API authorisation.
- Local `sub` from `new_id()`, `uuid4()` or the email — a new identity on every login, or personal
  data in a claim that is logged; `uuid5` is stable and stateless.

## Consequences

- One indexed lookup per authenticated request; provisioning happens on the first request of a new
  (`iss`, `sub`), including pending door assignments.
- A Cognito user deleted and created again with the same email gets 403 `identity_conflict` until an
  administrator relinks it by hand.
- One more Lambda (`pre_token`, logs-only role) and one more log stream; both inside the always-free
  allowances.
- A revoked access token still works against the API until it expires (15 minutes).
- Controls: S-28 in `11-security.md`; log fields `actor_id` (`users.id`) and `subject_hash`.
