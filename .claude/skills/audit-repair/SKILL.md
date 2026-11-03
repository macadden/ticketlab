---
name: audit-repair
description: Bounded root-cause fix for a TicketLab bug or broken behaviour (not just a failing test) - find the cause with evidence, apply the smallest fix, validate, and stop after two failed attempts.
argument-hint: "[symptom or failing behaviour]"
---

# Audit and Repair

Issue: $ARGUMENTS

## Workflow

1. Reproduce or locate the failure with evidence (test output, log line, request id). Read the spec section that defines the expected behaviour.
2. Identify the root cause in the narrowest component. Name the layer (domain, service, adapter, router, task, Lambda, frontend, infra).
3. Apply the smallest safe edit at that layer. No refactors, no new dependencies, no spec changes without asking.
4. Validate with the minimal command (`check <area>` or one test).
5. If validation fails, make one more targeted attempt based on the new evidence.
6. Stop after two failed attempts on the same issue, or immediately when the cause is missing infrastructure, credentials, AWS state or a spec gap.

## Constraints

- No speculative edits, no repeated loops without new evidence.
- No destructive commands (blocked in `.claude/settings.json`); never read or print `.env` files or secrets.
- Do not weaken tests, security controls or limits to make the symptom disappear.
- Do not touch unrelated `.claude/` files.

## Deliverables

Root cause, files changed, commands and results, attempts used and stop reason, blockers and next steps.
