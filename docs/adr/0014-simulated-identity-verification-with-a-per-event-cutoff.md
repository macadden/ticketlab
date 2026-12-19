# 0014 · Simulated identity verification with a per-event cutoff

- Status: accepted
- Date: 2026-12-19

## Context

The waiting room (CU-17) needs a rule that makes extra accounts expensive at on-sale time. The
previous rule required accounts to be at least 24 hours old (a per-event minimum account age,
measured from `users.created_at`). Account age is cheap to fake: OWASP describes Account Creation (OAT-019) as
creating "multiple accounts for subsequent misuse", so an attacker can create accounts in bulk days
early and let them age. The handbook lists exactly that among the possible signs of account
creation: "Accounts created, but are not used immediately" (quoted from the handbook in a Google
Cloud summary; see Sources). Email binding (S-22) limits one account per canonical email, but emails are
also cheap.

Ticketmaster Verified Fan is the industry reference: fans register for an event's presale, the
registration closes at a fixed time days before the sale, "a lottery-style process" decides who gets
an access code, and the code "is unique to your account". The project needs the same shape without a
paid identity provider or real identity documents.

## Decision

Add CU-18: a buyer verifies their national ID (DNI) through the `IdentityVerifier` port. The only
adapter is `FakeIdentityVerifier`, a simulated provider behind `fake_kyc_enabled`, built exactly like
the fake payment gateway: the result arrives through a signed webhook (timestamp + HMAC with its own
secret) and an anti-corruption layer turns it into `IdentityResult` (F9 in `04-flows.md`). One DNI
binds to one account, stored only as `HMAC-SHA256(dni_pepper, dni)` plus its last 3 digits, and never
changes once approved (S-29).

Joining a waiting room requires the DNI to be verified before a cutoff that each event publishes:
`on_sale_at - identity_lead_hours` (24 hours by default; the organizer may raise it). The cutoff is
measured from `users.identity_verified_at`, never from `users.created_at`. The account-age guard
and its event field are removed; `IdentityLevelGuard` and `IdentityCutoffGuard` replace them
(S-21 in `12-bot-defense.md`).

## Alternatives considered

- A third-party identity verification (KYC) provider now — charged per check, outside AWS, and it
  would make the project handle real identity documents; the port keeps that path open.
- Email-only identity (S-22 alone) — emails cost nothing to create in bulk.
- SMS verification — paid messages (already rejected in `12-bot-defense.md`), and phone numbers can
  be bought in bulk.
- Account age measured from `users.created_at` — accounts created early for later misuse are the
  OAT-019 pattern, so age proves nothing about who holds the account.

## Consequences

- Buyers of a queued event must verify their DNI ahead of time; the event page and the
  `identity_verified_too_late` error show the cutoff, as Verified Fan shows its registration close.
- In the simulation a user approves their own verification, like the fake gateway (accepted risk in
  `11-security.md`); the control is real only once a real provider replaces the adapter.
- A new secret pair in `ticketlab/app` (`dni_pepper`, `kyc_webhook_hmac_secrets`), never in a Lambda;
  `dni_pepper` cannot rotate without every user verifying again.
- The purchase limit stays per `identity_hash`: with one email and one DNI per account, an identity
  stands for one verified person in a queued event.
- The PDF prints the masked DNI; the door check stays a manual venue procedure.

## Sources

- OWASP Automated Threats to Web Applications, OAT-019 Account Creation, summary "Create multiple
  accounts for subsequent misuse":
  <https://owasp.org/www-project-automated-threats-to-web-applications/assets/oats/EN/OAT-019_Account_Creation.html>
  (checked 2026-12-19). Primary source.
- Google Cloud, "Top 10 use cases for reCAPTCHA Enterprise to defend against OWASP Web-Automated
  Attacks", section "Account Creation", "Possible signs for account creation", which credits the
  OWASP Automated Threat Handbook Web Applications Version 1.2 for that content:
  <https://services.google.com/fh/files/misc/owasp_handbook_again.pdf> (checked 2026-12-19).
  Secondary source quoting the handbook; the handbook PDF itself could not be retrieved.
- Ticketmaster, "How to Get Tickets to RENAISSANCE WORLD TOUR" (registration that closes at a fixed
  time days before the sale, lottery-style selection, codes unique to the account): <https://discover.ticketmaster.com/beyonce/> (checked
  2026-12-19).
