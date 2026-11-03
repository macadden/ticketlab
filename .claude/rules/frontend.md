---
paths:
  - "frontend/**"
---

# Frontend rules (React + TypeScript + Redux Toolkit)

Spec: `docs/spec/07-frontend.md`, `06-api.md`, `11-security.md`.

- Vite + React + TypeScript with `"strict": true`, `noUncheckedIndexedAccess` and `noImplicitOverride`. No `any`, no `@ts-ignore`; use `unknown` and narrow.
- API types are generated: `npm run gen:api` runs `openapi-typescript` against the backend's `/openapi.json` into `src/api/schema.d.ts`. Never hand-write request or response types.
- Server state lives in RTK Query (`src/api/`), one `createApi` with `tagTypes` for invalidation. Redux slices only for client state: `auth`, `checkout`, `ui`.
- Forms use `react-hook-form` + `zod`; validation messages in Spanish, code and identifiers in English.
- Responsive, mobile-first layouts. There is no native app; every screen must work at 375 px width. The door scanner is a normal route (`/door`) for any user assigned to an event.
- Camera access only works in a secure context (HTTPS or `localhost`). The scanner always offers manual code entry as a fallback.
- The app calls the API on the same origin (`/api/v1/...`, `/checkin`); in development Vite proxies those paths. Never hard-code hosts.
- Auth through the `AuthProvider` strategy: `CognitoAuthProvider` (`oidc-client-ts`, PKCE, `InMemoryWebStorage`) in `aws`, `DevAuthProvider` in `local`. Tokens live only in memory: never `localStorage` or `sessionStorage`, never in URLs or logs. Request only the `openid email` scopes. After sign-in, call `GET /api/v1/me` and keep `{id, email, roles}` in the `auth` slice; never decode tokens or use the token's `sub` as the user id. Logout revokes the refresh token (`/oauth2/revoke`) and redirects to Managed Login `/logout`; never call `GlobalSignOut`.
- Errors: branch on the problem `code` (typed from the generated schema), never on `title` or `detail`; Spanish messages come from one table (`src/api/errorMessages.ts`) with a generic fallback; 5xx screens show the `request_id` as a support code (`docs/spec/15-errors.md`). Never log tokens or API response bodies with `console`.
- Render user content as text only: `dangerouslySetInnerHTML`, `eval` and `new Function` are forbidden; links from data must be `https:`.
- The app must run under the CSP in `11-security.md`: no inline scripts or `<style>` blocks; from iteration 2 the only third-party host is `challenges.cloudflare.com` (Turnstile).
- Waiting room (iteration 2): poll at the server's `retry_after_s`; keep admission and Turnstile tokens in memory only.
- Poster upload: request a presigned POST, upload directly, then call the confirm endpoint.
- Tests: Vitest + Testing Library; MSW for API mocks. Cover the `checkout` slice and the reservation flow.
- Accessibility: semantic elements, labelled inputs, visible focus, colour is never the only signal (the scanner shows text plus colour).

## Design and UI workflow (global skills)

- Designing or restyling a screen goes through the `ui-design` skill, which drives the global `impeccable` skill. Plain data wiring (RTK Query, slices, forms logic) goes through `frontend-rtk`.
- `impeccable` context files live in `frontend/`: `frontend/PRODUCT.md` (product truth, from `docs/spec/01-product.md` and `07-frontend.md`) and `frontend/DESIGN.md` (tokens, type, components). Once written, every screen follows `DESIGN.md`; changing the visual world is a redesign the user asks for explicitly.
- Mode: catalogue and event detail are `Persuade` at most; checkout, my tickets, organizer and door screens are `Operate`. The door scanner is used one-handed at a dark venue entrance: large result, high contrast, text plus colour.
- `impeccable` never overrides these rules: no `<style>` blocks or inline scripts (CSP in `11-security.md`), no new runtime dependency or web font host without `npm install` approval and a CSP check, Spanish UI copy, works at 375 px. Self-host fonts under `frontend/public/fonts/`. Never apply `impeccable live` CSP patches to committed files.
- React performance follows the global `vercel-react-best-practices` rules that fit a Vite SPA: `bundle-*` (use `React.lazy` + `Suspense` instead of `next/dynamic`; lazy-load the scanner and organizer routes), `rerender-*`, `rendering-*`, `js-*`. Ignore `server-*` and RSC rules, `client-swr-dedup` (RTK Query already dedupes) and `client-localstorage-*` (tokens never leave memory).
- Visual checks use the global `playwright-cli` skill against `npm run dev`, at 375 px and 1280 px. Its working files stay in the git-ignored `.playwright-cli/`; screenshots used by `impeccable` stay in `.impeccable/review/`.
- Before a UI change is done, `ui-review-agent` reviews it (read-only).
