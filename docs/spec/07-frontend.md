# 07 · Frontend

A single-page app built with Vite, React, TypeScript in strict mode, Redux Toolkit and RTK Query.
There is no native mobile app: every screen is responsive (mobile first, works at 375 px).

## Screens

| Screen | Route | Role | What it demonstrates |
| --- | --- | --- | --- |
| Catalogue and search | `/` | public | RTK Query with arguments, debounced search, loading and empty states |
| Event detail | `/events/:id` | public | Poster from CloudFront, quantity selector with availability; from iteration 2, for queued events, the identity cutoff ("Verificá tu DNI antes del <fecha>") with a link to `/me/identity` |
| Checkout with countdown | `/checkout/:reservationId` | buyer | `checkout` slice with `expiresAt` and the server clock offset (`server_time`), 409 handling, expired reservation state, cancel button |
| Fake gateway | `/fake-gateway/:paymentId` | buyer | Approve or reject the payment |
| My tickets | `/me/tickets` | buyer | Polls every 3 s (up to 2 minutes) until the PDF is ready; download by navigating to the presigned URL (`window.location.assign`), never `fetch` |
| Notifications | bell in the header | any | Polls every 15 s; unread counter |
| Organizer dashboard | `/organizer`, `/organizer/events/new`, `/organizer/events/:id` | organizer | Forms with react-hook-form + zod; presigned POST upload + confirm; publish; stats |
| Door staff | `/organizer/events/:id/door` | organizer | Assign and remove door staff by email; the message is identical whether or not the account exists, and the list shows emails only (no "active" state) |
| Waiting room (iteration 2) | `/events/:id/queue` | buyer | Turnstile widget; `waiting_for_draw` (draw time), `drawing`, then position and estimate once `queued`; polling at the server's `retry_after_s`; stores the admission token in memory only; `identity_verification_required` and `identity_verified_too_late` (with `cutoff_at`) lead to `/me/identity` or explain the cutoff; `admission_used` goes to the checkout of `reservation_id` while it is held, and otherwise shows that the turn was used ("Ya usaste tu turno para este evento") with no way back into the queue; `admission_expired` offers to rejoin at the back ("Tu turno venció. Podés volver a la fila") |
| Identity verification (iteration 2) | `/me/identity` | buyer | Enter the DNI (digits only), start the verification, then show its status (pending, approved with the masked DNI, or a generic rejection with a retry) |
| Fake identity provider (iteration 2) | `/fake-kyc/:sessionId` | buyer | The four test outcomes (`approve`, `reject_mismatch`, `reject_unreadable`, `manual_review`); only with `fake_kyc_enabled` |
| Door scanner | `/door` | assigned door staff | Pick an assigned event (`GET /me/door-events`, which also completes the staff member's `door_access` sync), camera QR reading with the `Html5Qrcode` core class (not `Html5QrcodeScanner`, whose built-in UI injects inline styles that the CSP blocks), manual entry fallback, large green/red result with text |
| Dev login | `/dev-login` | — | Local mode only: pick an email and roles, gets a dev token |

## State

- `src/api/api.ts`: one `createApi` with `fetchBaseQuery` (base `/api/v1`, bearer token from the
  `auth` slice) and `tagTypes: ["Event", "Reservation", "Ticket", "Notification"]`.
- Slices: `auth` (the `GET /me` result `{id, email, roles}`; never tokens and never the token's `sub`), `checkout` (active reservation id and `expiresAt`), `ui` (toasts).
- Everything else is RTK Query cache. Mutations invalidate tags (publish → `Event`, reserve → `Event`
  and `Reservation`).
- Check-in uses a separate endpoint definition with base URL `/` (it is `POST /checkin`, outside `/api/v1`).
- Poster images use the relative URL `/` + `poster_key` (CloudFront `/posters/*`); the poster upload
  posts the presigned form directly to the URL returned by the API (MinIO locally, the regional S3
  host in AWS, which the CSP's `connect-src` allows).

## Typing

- `npm run gen:api` → `openapi-typescript http://localhost:8000/openapi.json -o src/api/schema.d.ts`.
  CI fails if the generated file differs from the committed one.
- Components use the generated types through aliases in `src/api/types.ts`
  (`type EventDetail = components["schemas"]["EventDetail"]`).

## Auth (Strategy)

- `src/auth/AuthProvider.ts` defines the interface; `CognitoAuthProvider` and `DevAuthProvider`
  implement it; the build-time variable `VITE_RUNTIME` picks one. Screens never import a concrete provider.
- `aws` mode: `oidc-client-ts` with Cognito Managed Login, Authorization Code + PKCE, `userStore`
  set to `InMemoryWebStorage`: tokens live only in memory (S-08). Requested scopes: `openid email`
  only. Access tokens are renewed with the in-memory refresh token (`automaticSilentRenew` with
  refresh tokens, no iframe). On a full page reload memory is empty, so the app calls
  `signinRedirect()` as a top-level navigation; the Managed Login session cookie answers without a
  password and the app returns to the route saved in the `state` parameter. Never iframe-based
  silent renew: `frame-ancestors`/`X-Frame-Options` on the Cognito domain and the CSP would block it.
  `prompt=none` is not relied on. Logout posts
  the refresh token and the app client id to Cognito's `/oauth2/revoke`, clears the in-memory user and
  sends the browser to the Managed Login `/logout` endpoint with `client_id` and `logout_uri` (F0 in
  `04-flows.md`). Cognito endpoints that the discovery document does not list are configured
  explicitly in the client metadata.
- `local` mode: `/dev-login` calls `POST /api/v1/auth/dev-token`; the route does not exist in `aws` builds.
- After every sign-in (both modes) the app calls `GET /api/v1/me` and stores its result in the `auth`
  slice. Screens use that `id` and those `roles`; they never decode tokens or read `sub`, `email` or
  `cognito:groups` from them, so local and AWS behave the same.
- Route guards read `roles` from the `auth` slice (`organizer`); door screens rely on `GET /me/door-events`.
  Guards are UX only: the API enforces every rule.

## Security rules

- Render user content as text only. `dangerouslySetInnerHTML`, `eval`, `new Function` and inline
  event-handler strings are forbidden (ESLint rule `react/no-danger`).
- Links built from data must be validated to `https:`; external links use `rel="noopener noreferrer"`.
- The app must run under the CSP in `11-security.md`: no inline scripts or `<style>` blocks; from
  iteration 2 the only third-party host is `challenges.cloudflare.com` for Turnstile (script and frame).
- Turnstile tokens and admission tokens are sent once and never stored outside memory. The DNI
  lives only in the form state until it is sent, never in storage, URLs or logs (iteration 2).
- Never log tokens or put them in URLs.

## Development setup

- Vite proxies `/api` to `http://localhost:8000` and `/checkin` to the local check-in shim
  (`POST /api/v1/dev/checkin`, mounted only in `local` mode, which invokes the Lambda handler module).
- Presigned URLs point to `http://localhost:9000` (MinIO's published port, `s3_public_endpoint_url`);
  MinIO's CORS allows `http://localhost:5173` for `POST`.
- SPA routing in AWS: deep links (`/events/:id`, `/callback`) are rewritten to `/index.html` by a
  CloudFront Function on the default (S3) behaviour only. Never use distribution-wide custom error
  responses for that: they would also replace the API's 403 and 404 problem details with
  `index.html`.
- Camera access needs a secure context: `localhost` works on the laptop; for a real phone on the
  LAN use `mkcert` certificates with `vite --host`.

## Testing

Vitest + Testing Library + MSW. Required coverage: the `checkout` slice (timer, expiry, device clock
skewed against `server_time`), the reservation flow (reserve → checkout → success and 409 paths) and
the scanner result states. A test over the `npm run build` output fails if `dist/index.html` contains
an inline `<script>` or `<style>` block; if one appears, fix the build configuration, never loosen
the CSP.
