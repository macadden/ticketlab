---
name: ui-design
description: Use when designing, redesigning, restyling or polishing a TicketLab screen or component in frontend/ (layout, visual hierarchy, typography, colour, states, motion, UX copy). Drives the global impeccable skill inside TicketLab's spec, CSP and accessibility rules, then hands data wiring to frontend-rtk.
argument-hint: "[screen or route, e.g. /checkout/:reservationId]"
---

# UI Design

Target: $ARGUMENTS

Global skills used: `impeccable` (`~/.agents/skills/impeccable/SKILL.md`), `playwright-cli`,
`vercel-react-best-practices`. TicketLab rules in `.claude/rules/frontend.md` win on any conflict.

1. **Spec.** Read the screen row in `docs/spec/07-frontend.md`, its endpoints in `06-api.md` and the states it must show (loading, empty, error, 409, 429, expired reservation, PDF pending). Do not design screens or fields the spec does not define.
2. **Context.** Load `impeccable` and run its `context.mjs` once with `--target <file>`, cwd at `frontend/`. If `frontend/PRODUCT.md` is missing, run `impeccable init` (seed it from `01-product.md` and `07-frontend.md`; ask the user only what the spec does not answer). If `frontend/DESIGN.md` is missing and code exists, run `impeccable document`; on the first screen, `impeccable shape` and new work create it.
3. **Mode.** Pick it per surface as in `.claude/rules/frontend.md` (`Operate` for checkout, tickets, organizer and door; `Persuade` at most for catalogue and detail).
4. **Plan before code.** For a new screen run `impeccable shape <screen>` and show the user the layout and states before building. For an existing screen use the matching command (`layout`, `typeset`, `colorize`, `clarify`, `harden`, `adapt`, `polish`).
5. **Build** inside the TicketLab constraints: React + strict TypeScript components, styles in CSS files or modules (no `<style>` blocks, no inline scripts), generated API types, Spanish copy, text plus colour for every status, visible focus, works at 375 px. Data fetching and state go through `frontend-rtk`. Apply the `vercel-react-best-practices` rules listed in the frontend rules (lazy routes with `React.lazy`).
6. **Verify once, in a batch.** With `npm run dev` running, use `playwright-cli` to capture the route at 375 px and 1280 px (and each special state through MSW or seeded data) into `.impeccable/review/`. Fix everything found in one pass; at most one more round.
7. **Review.** Delegate to `ui-review-agent` with the changed files and the screenshots. Apply its must-fix items.
8. **Validate.** `cd frontend && npm run lint && npm run typecheck && npm run test -- --run`, plus `npm run build` when routes or config changed.
9. **Report.** Screens changed, `DESIGN.md` changes, screenshots taken, review findings fixed or deferred, check results.
