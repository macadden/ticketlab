---
name: goals
description: Thin dispatcher for a concrete TicketLab goal ("make the reservation flow pass", "get Day 4 done", "is this ready to push?"). Picks the specialised skill or agent, runs the smallest useful checks and reports.
argument-hint: "[goal in plain words]"
---

# Goals

Goal: $ARGUMENTS

Do not repeat the specialised instructions here; load the skill or delegate to the agent.

## Route the goal

| Goal looks like | Use |
| --- | --- |
| Implement a day of the plan | `roadmap-day` |
| Implement a use case CU-xx across backend and frontend | `feature` |
| Add or change a REST endpoint | `backend-endpoint`, then `api-contract-agent` |
| New external dependency or AWS swap of a local one | `port-adapter` |
| New or changed Celery task, outbox event or consumer | `celery-task`, then `async-review-agent` |
| Model or schema change | `alembic-migration`, then `migration-check-agent` |
| Design, restyle or polish a screen | `ui-design`, then `ui-review-agent` |
| React screen, RTK Query, Redux slice | `frontend-rtk` |
| Lambda handler | `lambda-function` |
| Run tests, lint, types, build | `check` |
| Compose or Dockerfile change | `docker-validation` |
| Endpoint coverage against the spec | `api-endpoint-audit` |
| Failing test with a small fix | `test-repair-agent` (or `audit-repair` for non-test bugs) |
| Security-sensitive change | `security-review-agent` |
| Python 3.14 support, dependency upgrade, vulnerability or "are we still safe?" | `runtime-watch` |
| Anything that creates or changes AWS resources | `aws-cost-guard-agent` first, then the user runs `/aws-provision` |
| Decision not covered by the spec | `adr` |
| Push to GitHub | the user runs `/release-and-push` |

When the goal spans several rows, run them in the order of the table and stop at the first blocker.

## Report

Goal, workflow chosen, commands executed, result, files changed, remaining issues, and one recommended next step.
