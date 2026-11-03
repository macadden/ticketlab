---
name: roadmap-day
description: Implement one day of the TicketLab plan in docs/spec/09-roadmap.md (Day 1A, 1B, 1C, then Day 2 to Day 10, or an iteration 2 item such as CU-12 or CU-17), with a task list, spec-driven steps, tests and a day-end check.
argument-hint: "[day or part, e.g. 1A or 3, or iteration-2 use case, e.g. CU-12]"
disable-model-invocation: true
---

# Roadmap Day

Target: $ARGUMENTS

## 1. Scope the day

1. Read the bullet for this day in `docs/spec/09-roadmap.md`, then every spec file it references. For iteration 2 items, read the row in the Iteration 2 table and the use case in `01-product.md`.
2. Read the previous day's checkbox state (for Day 1 parts, the previous part: 1A before 1B, 1B before 1C; Day 2 needs 1A, 1B and 1C). If an earlier day is unchecked, say which items are missing and ask whether to continue.
3. Turn the bullet into a task list (TaskCreate), one task per deliverable, plus a final "Day check" task.
4. Name, for each task, the spec section it implements and the security controls (S-xx) involved. If the spec is silent or contradictory, stop and ask before coding.

## 2. Build in dependency order

Domain → ports → services → adapters (local first) → routers or tasks → frontend → tests. Use the matching skill for each piece (`backend-endpoint`, `port-adapter`, `celery-task`, `alembic-migration`, `frontend-rtk`, `lambda-function`). Do not commit: leave every change in the working tree and list the files in the report. Commits and pushes happen only when the user asks, through their `git-commit` skill and `/release-and-push`.

Week 2 days (8–10) create AWS resources: before any of them, delegate to `aws-cost-guard-agent`, then tell the user to run `/aws-provision <step>`. Never create AWS resources from this skill.

## 3. Day check

1. Run `check all` (or the narrowest areas touched).
2. Confirm the scenario tests and the runtime guard tests (`check runtime`) that exist so far are green. If the day added or upgraded a dependency, run `runtime-watch` and report its verdict.
3. Delegate to `security-review-agent` for the day's diff when it touches auth, tokens, webhooks, reservations, uploads, PDFs or infrastructure.
4. Tick the day's checkbox (or the part's, for Day 1A/1B/1C) in `09-roadmap.md` only when every deliverable is done and checks pass. If something is cut, leave it unchecked and list it.

## Report

Done, not done (with reason), commands and results, controls implemented with test names, and the first task for the next day.
