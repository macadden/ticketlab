---
name: api-endpoint-audit
description: Read-only audit of the whole TicketLab API surface against docs/spec/06-api.md - which endpoints exist, which match the spec, which are tested and which edge cases (auth, ownership, validation, limits, idempotency, errors) are missing. Use before Day 7, Day 10 and any release.
---

# API Endpoint Audit

Complements `api-contract-agent` (one flow, deep) with a systematic, repository-wide view. Read-only:
do not edit code unless the user asks.

## Workflow

1. Inventory the spec: every row in `06-api.md`, with its scope (MVP or iteration 2).
2. Inventory the code: routers under `backend/app/api/v1/` (and `app/main.py` mounts), the `checkin` Lambda route in `lambdas/template.yaml`.
3. Match them: spec-only (not built), code-only (undocumented), and mismatches in method, path, auth, status or response model. Iteration 2 routes present in the MVP build are findings.
4. For each built endpoint, map tests in `backend/tests/` (and Lambda tests) and classify: covered, partially covered, missing.
5. Check per endpoint: 401 without token, 401 for a token without a verified `email` claim, the caller resolved to `users.id` (never the token `sub`), 404 for another user's resource, 422 for a malformed UUID in the path, 422 for extra and out-of-range fields, role check, rate limit (429), idempotency (`Idempotency-Key` on reservations), conflict (409), problem-details body with `request_id` and the exact `code` from `docs/spec/15-errors.md`, the audit events from `14-logging.md` (success and refusal), and the runtime gate (dev routes and fake gateway absent with `runtime=aws`).
6. Compare test payloads with real frontend payloads (headers, multipart poster upload goes to S3 directly, not to the API).
7. Cross-check the eleven MVP scenario tests and `tests/security/` against the controls they claim.

## Deliverables

1. Endpoint inventory: method, path, scope, auth, implemented (yes/no), response model.
2. Coverage matrix: endpoint → status → missing assertions.
3. Likely runtime regressions the current tests would not catch.
4. Prioritised list of tests to add, with reason.

Severity: critical (security or money), medium (contract), low (cosmetic).
