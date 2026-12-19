---
name: release-and-push
description: Run the full TicketLab validation and safely push the current branch's commits to GitHub. Only when the user explicitly asks to push, release or sync.
disable-model-invocation: true
---

# Release and Push

## Safety rules

- The current branch is the source of truth. Do not create or switch branches unless asked.
- Pushing to `main` is allowed only when the user confirms `main` is the target.
- Never force-push, reset, clean, amend, squash or rewrite commits (several are blocked in `.claude/settings.json`).
- Never stage or push `.env*` files (except `.env.example`), keys, certificates, database dumps, `node_modules`, `.venv`, build output, `.playwright-cli/` or draft files.
- Uncommitted changes: stop and report them unless the user asks to include them and they are safe.
- Any failing check: stop. Do not push, and do not hide, weaken or delete tests.

## Step 1: Validate

1. `make lint` and `make test` (backend, Lambdas, frontend).
2. The twelve MVP scenario tests pass (`check scenarios`).
3. `cd frontend && npm run build`.
4. Generated API types are current: `git diff --exit-code frontend/src/api/schema.d.ts` after `npm run gen:api` with the backend running (skip with a note if the backend is not up).
5. `docker compose -f infra/compose.local.yml config --quiet` and the same for `compose.aws.yml`.
6. `gitleaks detect --no-banner --redact`, the runtime guard tests (`check runtime`) and `runtime-watch` (pip-audit for backend and Lambdas, npm audit, floors, risk register). Any critical or high finding stops the push; report it with the suggested fix.
7. `git status --short`, `git diff --stat`, and `git log --oneline @{u}..HEAD` to list what will be pushed; check the list for forbidden files.

## Step 2: Push

1. `git branch --show-current`; confirm the remote (`git remote -v`) is the intended GitHub repository.
2. `git push origin <branch>` (asks for confirmation by settings design). Never `--force`.
3. Verify and summarise: commit range, checks run and results, remote, branch.

## When blocked

Report the exact condition and the command or file that caused it, and stop.
