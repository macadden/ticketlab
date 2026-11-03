---
name: frontend-rtk
description: Use when changing React screens, routes, RTK Query endpoints, Redux slices, auth strategy or frontend tests in TicketLab's frontend/ (Vite, strict TypeScript, Redux Toolkit).
---

# Frontend (React + RTK Query)

0. If the change is about how a screen looks or reads (layout, styling, copy, states), start with `ui-design`; this skill covers data and state.
1. Read the screen row in `docs/spec/07-frontend.md` and the endpoint in `06-api.md`.
2. Types: regenerate with `npm run gen:api` against the running backend; import through aliases in `src/api/types.ts`. Never hand-write request or response types; no `any`, no `@ts-ignore`.
3. Server state in RTK Query (`src/api/api.ts`) with `providesTags` / `invalidatesTags`. Redux slices only for `auth` (the `GET /me` result `{id, email, roles}`, never tokens or the token's `sub`), `checkout` (reservation id, `expiresAt`) and `ui`.
4. API calls go to same-origin paths (`/api/v1/...`, `/checkin`); never hard-code hosts or put tokens in URLs.
5. Auth only through the `AuthProvider` strategy; tokens in memory only (no `localStorage`, `sessionStorage` or cookies).
6. States: loading, success, empty, error, plus the TicketLab cases: 409 sold out or active reservation, 429 rate limited or abandonment penalty, expired reservation, PDF still pending.
7. Forms with react-hook-form + zod; user-facing messages in Spanish, identifiers in English.
8. Security: render user content as text; no `dangerouslySetInnerHTML`, `eval` or inline styles that break the CSP; external links `https:` with `rel="noopener noreferrer"`.
9. Responsive and accessible: works at 375 px; labelled inputs; visible focus; colour never the only signal. Visual tokens and components come from `frontend/DESIGN.md` when it exists.
10. Performance: apply the global `vercel-react-best-practices` rules for a Vite SPA (`bundle-*`, `rerender-*`, `rendering-*`, `js-*`); lazy-load heavy routes (scanner, organizer) with `React.lazy`. Skip its server, RSC, SWR and localStorage rules.
11. Tests with Vitest + Testing Library + MSW. Validate with `cd frontend && npm run test -- --run`, `npm run typecheck`, `npm run lint`, and `npm run build` when routes or config changed. Report warnings separately from failures.
12. When markup or styles changed, delegate to `ui-review-agent`.
