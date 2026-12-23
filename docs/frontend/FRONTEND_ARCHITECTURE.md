# Frontend architecture

The frontend is an independent React + TypeScript single-page application under `frontend/`.
It talks only to the documented `/v1` JSON/SSE API and never depends on the legacy server-rendered
Jinja dashboard, HTML routes, provider SDK secrets or external CDNs.

## Running the console

### 1. Frontend independently (Vite dev server + live backend)

```sh
# terminal 1: start the backend (disposable Compose project)
docker compose -f compose.demo.yaml up -d --build
docker compose run --rm --no-deps --entrypoint cat init /secret/demo

# terminal 2: start the console with /v1 proxied to the backend
cd frontend
npm ci
npm run dev
# open http://localhost:5173
```

The dev server proxies `/v1`, `/healthz` and `/readyz` to `http://127.0.0.1:8491` by default
(matching `compose.demo.yaml`). Override with `USAGEGATE_API_ORIGIN=http://127.0.0.1:PORT npm run dev`.
Use `localhost` consistently so the `__Host-` Secure SameSite=Strict session cookie is first-party.
For non-localhost deployments use HTTPS and set `USAGEGATE_FRONTEND_ORIGINS` to the explicit
console origin.

### 2. Frontend with development demo fixtures

```sh
cd frontend
npm run dev:demo
# or a production bundle containing only the demo adapter
npm run build:demo && npm run preview -- --outDir dist
```

Demo mode is a **build-time** mode (`--mode demo`, compile-time `__DEMO__`). It is visibly marked
"Demo data", "Simulated agent", and never falls back automatically when a live server fails.
The demo adapter is tree-shaken/excluded from the normal production build.

### 3. Production frontend build

```sh
cd frontend
npm ci
npm run typecheck
npm run lint
npm test -- --run
npm run build          # -> frontend/dist (includes sourcemaps)
```

Serve `frontend/dist` as static assets behind the same origin/reverse proxy as `/v1`, with
long-lived immutable caching for hashed `assets/*` and `no-cache` for `index.html`. No runtime
environment variables are needed by the live build. All fonts are bundled under `dist/assets`.

### 4. Tests and visual QA

```sh
cd frontend
npm test -- --run                 # Vitest + Testing Library
npm run e2e                       # Playwright demo E2E (uses port 5199; override E2E_PORT)
npm run screenshots               # regenerates docs/frontend/screenshots/
```

`E2E_PORT` avoids a locally occupied port. `E2E_BASE_URL=http://localhost:5173 npm run e2e`
runs the E2E suite against a live console (the backend-live instrumentation spec additionally
requires a `CREDS` file and is skipped otherwise).

## Technology and rationale

- **React 19 + TypeScript strict** with `noUncheckedIndexedAccess`, `noUnusedLocals`, strict
  compiler settings (`tsconfig.app.json`).
- **Vite 8 + Tailwind CSS 4** with CSS tokens and `@theme inline` mapping; no runtime CSS-in-JS.
- **TanStack Query 5** for server state, cancellation via `AbortSignal`, stale times, bounded
  read-only retries (`retryable` errors max 2) and disabled mutation retries (financial writes are
  never replayed automatically).
- **TanStack Table 8** for request/key tables, column selection, sorting and pagination.
- **React Router 7** with lazy route modules per domain page.
- **Apache ECharts 6** loaded locally for all charts; no external maps/geo/CDN.
- **Radix UI primitives**, **Motion**, **Lucide**, **Zustand** (persisted UI preferences only),
  **React Hook Form + Zod** (validated financial forms), **Sonner** toasts.

## Directory structure

```
frontend/src/
  api/                 typed API contract, generated OpenAPI schema, HTTP client, SSE, errors, TanStack Query hooks
  app/                 router, navigation catalog, realtime subscription, shell (Sidebar/Topbar/CommandPalette/shortcuts)
  auth/                session provider, login, first-admin setup, session tests
  charts/              ECharts wrapper, theme tokens, formatting helpers
  demo/                development-only synthetic world, deterministic adapter, simulated planner, fixtures/tests
  design/              design-system primitives, layout, data/financial components, overlays, status, states
  features/
    overview/          financial overview + hero chart + attention/budget/anomaly panels
    analytics/         ranking/treemap/trend/heatmap exploration + drill-down
    requests/          dense explorer + request investigation sheet/timeline/attempts/E2 estimates
    budgets/           hierarchical budget tree/table + previews + windows/history/policies
    customers/         customer plan/identity registry + materialized budgets + usage history
    dimensions/        customer/project spend analytics views
    ledger/            balanced double-entry journal explorer
    reconciliation/    provider-day evidence comparison, imports, accounts, jobs
    uncertain/         uncertain/provisional/unpriced queues, write-off and price recovery
    leases/            client leases, with held and uncertain money shown separately
    design-lab/        four Overview design directions on one fixed data set (isolated route)
    providers/         capability/support matrix
    pricing/           catalog diff, candidate approval/rejection, history, sync jobs
    health/            operational status, durability, jobs, audit findings, explicit unavailable metrics
    alerts/            alert center, thresholds, channels, delivery diagnostics/redrive
    agent/             side panel + full workspace, streaming, evidence pane, proposals, bilingual/RTL
    admin/             API keys, team/sessions, audit, settings
    shared/            filter bar, budget status, series builder, charts, reason dialog, job polling
  i18n/                English-keyed interface text and the Arabic dictionary
  lib/                 exact BigInt money formatting, UTC/time helpers, lossless JSON parsing, class merge
  state/               persisted UI preferences (theme, sidebar, range, saved views, request columns)
  styles/              CSS tokens, theme, typography, reduced-motion rules
  test/                Vitest setup
e2e/                   Playwright smoke, requests, journey, failure-policy, accessibility, Design Lab,
                       screenshot, full-stack and live-backend specs
```

Dependencies point inward: feature pages → shared design/charts/lib → API client. `lib/money.ts`
and `lib/json.ts` have no React or network imports. The demo adapter imports the same API contract
and is isolated under `src/demo/`.

## API layer and contracts

- `src/api/openapi.json` is copied from `docs/frontend/openapi.json` and `npm run api:types` runs
  `openapi-typescript` into `src/api/schema.gen.ts`. The document has 88 operations. `src/api/schema.check.ts` fails the
  type check when a failure-policy or client-lease type stops matching the generated schema. Named request/response bodies are typed from generated
  schemas; `src/api/types.ts` declares record projection rows with documented contract gaps.
- `UsageGateApi` (`api/client.ts`) is the single interface every screen uses. Two bindings exist:
  `createHttpApi` (real `/v1`) and `createDemoApi` (demo build only).
- **Authentication:** the HTTP client performs the challenge/login handshake, stores the CSRF
  token only in memory, sends `credentials: "same-origin"`, includes `X-CSRF-Token` on every
  non-GET request, never puts credentials/session tokens in localStorage, and broadcasts session
  expiry to the shell on 401.
- **Errors:** normalized `ApiError` kinds map HTTP status to user actions
  (`unauthenticated`, `forbidden`, `not_found`, `conflict`, `validation`, `unavailable`, `network`,
  `unsupported`, `server`). Newer optional routes map framework 404/405 to an explicit
  `UnsupportedError` with a gap code. No raw error bodies/secrets are logged to the UI.
- **Cancellation/caching:** every query passes TanStack Query's `AbortSignal`; query keys are
  prefixed by organization UUID so tenant data cannot leak across sessions; sign-out cancels and
  drops cached tenant data before showing a new session.
- **Mutations:** financial commands include expected `version` and reason, are never retried
  automatically, and only invalidate/update after server confirmation. The UI never shows an
  unconfirmed financial change as successful.
- **Realtime:** `GET /v1/events` via EventSource; `invalidate` resource markers map to query
  invalidations (`budgets`, `alerts`, `spending`, `reconciliation`, `jobs`, `backlog`,
  `durability`). A 5s fallback refetch / `Last-Event-ID` reconnect is handled by the browser and
  the shell shows connection state.

## Exact money and domain rules

- Monetary wire fields are decimal strings (analytics) or integer nano-USD (management commands).
  `parseJson` re-quotes unsafe integer literals before `BigInt`; `stringifyJson` serializes BigInt
  as exact JSON integers. All arithmetic uses BigInt; rounding is half-even at the display
  boundary only. Chart geometry uses one documented lossy conversion (`toChartValue`) for pixel
  placement; displayed values always come from BigInt formatting.
- Financial categories stay separate everywhere: confirmed E1 charges, active holds, uncertain
  exposure, provisional policy charges, unpriced suspense, aggregate E3 unattributed adjustments.
- The UI never converts E2 client estimates into confirmed charges; offers only backend-defined
  write-off, recovery, reconciliation and approval workflows.

## Failure policies, client leases and archived requests

The rules follow `docs/FAILURE_SEMANTICS.md`, ADR-0023 and ADR-0024. `features/budgets/failureRules.ts`
holds them without React: the strictest policy on a budget chain wins, `fail_open` needs an explicit
acknowledgement, is refused on strict budgets and below a `fail_closed` one, and lease terms have fixed
limits. The server is still the authority. The console says in words that `fail_open` has no finite bound
on the money at risk. An archived request shows where its detail went, and totals say when some requests
have no detail.

The SDK routes `/v1/failure-policy` and `/v1/client-leases` are not used by the console. The lease list
reads `/v1/records/client-leases`.

## Languages

`t("English text")` looks the wording up in `src/i18n/ar.ts`. A missing entry shows English. A unit test
checks that every literal passed to `t()` has an entry and keeps its placeholders. Layout uses logical
CSS properties, so it mirrors in Arabic. Amounts, ids and times keep Latin digits.

The shell, navigation, shared components, failure policy and client lease screens are translated. Many
sentences inside other page bodies are still English.

## Design Lab and design preview

`/design-lab` shows four directions for the Overview (Terminal, Precision, Finance, Intelligence) on the
same fixed, invented data. It needs no sign-in and makes no API calls.

The Finance direction is also available as a preview on the real console. It is **off by default**, and it
only changes colour, radius and type tokens through `html[data-design="finance"]`, so data and behaviour
are the same. Turn it on in Settings → Appearance → Design preview, with "Toggle design preview" in the
command palette, or from the Design Lab. The top bar shows "Turn off" while it is on. To remove it, delete
the token block in `styles/index.css` and the `designPreview` preference.

## Development demo isolation

`vite.config.ts` defines `__DEMO__` only in the `demo` mode. `main.tsx` dynamically imports the
demo module only when that compile-time flag is set; the normal build has no runtime toggle and
never falls back to fixtures on network failure. Demo data is deterministic (seeded PRNG) and
computed from a columnar 90-day synthetic world so overview, analytics, budgets, requests,
ledger, reconciliation, alerts and agent tools reconcile with each other. It includes two
organizations, multiple projects/customers, 5 providers, 90 days, a +47% spike, retries,
uncertain/provisional exposure, unpriced usage, pricing history/change, reconciliation
discrepancies, subscription plans and seeded E2 estimates.

## Real-time and state ownership

- Server state: TanStack Query exclusively.
- URL state: filters, date/period deep links, selected rows, saved-view search strings, agent
  context; safe identifiers only (never amounts or secrets).
- Client preferences: Zustand `persist` stores only theme, sidebar, density, date range, saved
  filter names/search, column visibility, remembered org IDs/names and notification-read
  timestamp. No financial data, questions, answers or credentials are persisted.
- Agent conversations are held in memory for the current browser session (per summary).
