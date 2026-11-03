---
name: check
description: Run TicketLab tests and static checks for one area (backend, lambdas, frontend, scenarios, runtime, logging) or all, and summarise failures without hiding or repairing them.
argument-hint: "[backend | lambdas | frontend | scenarios | runtime | logging | all]"
---

# Check

Area: $ARGUMENTS (default: the areas touched by the current diff; `all` when unclear).

## Commands

| Area | Commands |
| --- | --- |
| backend | `cd backend && uv run ruff check . && uv run ruff format --check . && uv run mypy app && uv run pytest -q` |
| lambdas | `cd lambdas && uv run pytest -q <name>/tests` for each changed function (or all), `make lambdas-deps-check`, then `sam validate` |
| frontend | `cd frontend && npm run lint && npm run typecheck && npm run test -- --run`; add `npm run build` when routes, config or dependencies changed |
| scenarios | `cd backend && uv run pytest -q -m scenario` (the eleven MVP scenario tests in `09-roadmap.md`) |
| runtime | `cd backend && uv run pytest -q -m runtime` (Python 3.14 guard tests in `13-runtime.md`) |
| logging | `cd backend && uv run pytest -q -m logging && uv run pytest -q tests/unit/test_errors_registry.py` (logging and error-catalogue tests in `14-logging.md` and `15-errors.md`) |
| all | `make lint && make test` |

## Rules

- Prefer the focused command when a test file or area is named.
- Integration tests need Docker for testcontainers; if Docker or the local stack is missing, report the blocker. Do not start long-lived services.
- Do not install dependencies and do not repair code. For bounded repairs hand over to `test-repair-agent`.
- Never hide failures with `-k`, `--deselect`, `skip` or reduced output that drops errors.

## Report

Command, result, failing tests with one-line cause, warnings (separate from failures), environment blockers.
