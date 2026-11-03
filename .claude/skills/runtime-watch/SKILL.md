---
name: runtime-watch
description: Check that TicketLab's Python 3.14 runtime and dependencies are still safe and supported - risk register R-01..R-06, version floors, guard tests, pip-audit and npm audit - and report findings with suggested fixes without applying them. Use after any dependency change, before /release-and-push, when asked "are we still OK on 3.14?" or about vulnerabilities, and at least every 14 days.
argument-hint: "[optional focus: celery | pydantic | lambdas | vulns | all]"
---

# Runtime Watch

Focus: $ARGUMENTS (default: `all`).

1. Delegate to `runtime-watch-agent` with the focus. It is read-only and follows `docs/spec/13-runtime.md`.
2. Relay its report to the user in the user's language. If the verdict is "urgent", say so in the first line, before anything else, and stop other work until the user decides.
3. Do not apply any fix from the report. When the user approves one, carry it out as a separate task: `uv add <pkg>@<version>` or the matching file change (each dependency change asks for confirmation by settings design), then `check all`, `uv run pytest -q -m runtime` and `uv run pytest -q -m scenario`, then `security-review-agent` on the diff. A fix that would change a business flow, rule, API contract or S-xx control needs an ADR and the user's explicit agreement first.
4. With the user's approval, append the proposed row to the Watch log in `docs/spec/13-runtime.md`, and update the risk register or version floors there if a "Revisit when" condition was met (for example, Celery 5.7 final raises the Celery floor).

## Report

Verdict, urgent findings first, findings table with suggested fixes, risk register status, and the next date to run the watch (14 days later, or sooner if a fix is pending).
