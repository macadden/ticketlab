---
name: feature
description: Implement a TicketLab use case (CU-xx) or a cross-stack behaviour that spans FastAPI, Celery, Lambdas and the React frontend, keeping ports and adapters, the API contract and tests in step.
argument-hint: "[CU-xx or short behaviour]"
---

# Feature Workflow

Target: $ARGUMENTS

1. **Spec first.** Find the use case in `docs/spec/01-product.md`, its flow in `04-flows.md`, its endpoints in `06-api.md`, its tasks and keys in `05-async.md`, its screen in `07-frontend.md` and its controls in `11-security.md` / `12-bot-defense.md`. Check the Scope column: do not build iteration 2 items in the MVP.
2. **Plan.** List the pieces (domain rule, port, service, adapter, router, task, Lambda, screen, tests) and the order. If the spec is silent, stop and ask; once agreed, update the spec in the same change. Then run the plan through `plan-review-agent` as in section 2 ("Plan review") of `.claude/skills/roadmap-day/SKILL.md`, with the use case in place of the roadmap item, and wait for the user's OK before writing code.
3. **Contract.** Fix request and response schemas before writing either side. The frontend types come from `npm run gen:api`, never by hand.
4. **Backend first.** Domain and service with unit tests, then adapters, then the router (`backend-endpoint`) and tasks (`celery-task`). Side effects go through the outbox.
5. **Frontend.** Screen design with `ui-design`, RTK Query endpoint and wiring with `frontend-rtk`, with loading, empty, error, 409 and 429 states where they apply.
6. **Tests.** Unit (domain), contract (ports), integration (testcontainers), security (S-xx), Vitest + MSW. Keep the scenario tests green.
7. **Validate.** `check` for the areas touched; `api-contract-agent` for each changed endpoint; `ui-review-agent` for each changed screen; `security-review-agent` when controls are involved.
8. **Report.** Files changed, commands and results, controls covered, spec sections updated, remaining concerns.
