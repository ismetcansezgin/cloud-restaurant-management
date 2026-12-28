# Playwright E2E Test Suite (`tests/e2e/`)

Cross-browser end-to-end tests covering all 5 portals (`/login`, `/waiter`, `/kds`, `/qr/:token`, `/cashier`, `/manager`) across Desktop Chromium, Waiter Tablet, Android Chrome (`Pixel 7`), and iOS Safari (`iPhone 14`).

The existing zero-dependency Node contract tests (`test_*.mjs`) continue to run cleanly via `node --test tests/e2e/*.mjs` from the repository root without colliding with Playwright specs under `specs/*.spec.ts`.

## Setup

```bash
cd tests/e2e
npm install
npx playwright install chromium webkit
```

> On machines with Google Chrome already installed, you can reuse it without downloading Chromium by setting `PLAYWRIGHT_CHANNEL=chrome`.

## Running Tests

### Against Local Docker Compose (`https://localhost`)
```bash
cd tests/e2e
E2E_BASE_URL=https://localhost E2E_LIVE_STACK=true npm run test:e2e
```

### Against Kubernetes Ingress
```bash
cd tests/e2e
E2E_BASE_URL=https://<ingress-host> E2E_LIVE_STACK=true npm run test:e2e
```

### Against Static Frontend Preview (UI Smoke Only)
```bash
cd tests/e2e
E2E_BASE_URL=http://127.0.0.1:4173 npm run test:e2e:desktop
E2E_BASE_URL=http://127.0.0.1:4173 npm run test:e2e:mobile
```

### Useful Scripts
- `npm run typecheck` — strict TypeScript check for config, fixtures, and specs
- `npm run test:e2e:list` — list discovered Playwright tests across all 4 device projects
- `npm run test:node` — run existing `node --test test_*.mjs` contract tests

## Environment Variables
- `E2E_BASE_URL` / `LIVE_TLS_BASE_URL` — target base URL (default: `https://localhost`)
- `E2E_LIVE_STACK` — set to `true` to enable live gateway/backend assertions
- `PLAYWRIGHT_CHANNEL` — optional browser channel override (e.g. `chrome`) for Chromium projects
- `SEED_DEFAULT_PASSWORD` — seeded staff account password (default: `DemoPass123!`)
- `E2E_TENANT_SLUG` — primary seeded restaurant slug (default: `bistro-istanbul`)
- `E2E_SECONDARY_TENANT_SLUG` — secondary seeded restaurant slug (default: `aegean-kitchen`)

## Reusable Auth & Table Seeding Fixtures (Day 24)

Import `test` and `expect` from `../fixtures/index.js` instead of `@playwright/test` to reuse role authentication and idempotent test-table seeding across E2E specs:

- `fixtures/env.ts` — `E2E_TENANT_DOMAINS`, `E2E_STORAGE_KEYS` (`crm_access_token`, `crm_refresh_token`, `crm_user`, `crm_theme`), and `getSeededAccountForTenant(role, tenantSlug?)`.
- `fixtures/auth.ts` — `loginViaApi`, `injectSessionIntoContext`, `injectSessionIntoPage`, `loginAsRoleViaUi`, `loginAndOpenPortal`, and `createAuthenticatedPage`.
- `fixtures/tables.ts` — `DEFAULT_E2E_TEST_TABLES` (Tables `91` & `92`, safely above `scripts/seed.py`'s 12 seeded tables), `listTables`, `ensureTestTable` (idempotent on `409 Conflict` with optional reset to `"empty"`), `getTableQrToken`, `seedTestTables`, `resetTableToEmpty`, and `ensureMenuItemStock`.
- `fixtures/index.ts` — Playwright `test.extend<E2eFixtures>` providing:
  - `loginAs(role, options?)` — API login cached per `(tenantSlug, role)` within a test.
  - `openRolePage(role, options?)` — isolated authenticated `BrowserContext` + `Page` (auto-closed on teardown).
  - `seedTables(specs?, options?)` — manager-authenticated idempotent table seeding with optional QR token retrieval.

```ts
import { expect, test } from "../fixtures/index.js";

test("waiter sees seeded E2E table", async ({ openRolePage, seedTables }) => {
  const [table] = await seedTables();
  const { page } = await openRolePage("waiter");
  await expect(page.getByText(table.table.name)).toBeVisible();
});
```

`specs/fixtures.spec.ts` covers both offline mocked contract checks (all 4 staff roles via session injection + UI login flow) and an opt-in live-stack test gated by `E2E_LIVE_STACK=true` / `LIVE_TLS_BASE_URL`.

## Kubernetes Ingress Frontend Smoke Check (Day 25)

Verify the deployed Kubernetes Ingress endpoint (SPA fallback, `/assets/*` caching, missing-asset 404, security headers, `/healthz`, `/readyz`, backend service health routes, TLS handshake, and all 4 authenticated portals):

### Playwright Spec (`specs/k8s-ingress-smoke.spec.ts`)
```bash
cd tests/e2e
E2E_K8S_INGRESS_URL=https://localhost E2E_K8S_INGRESS=true npm run test:e2e:k8s
```

### Zero-Dependency CLI Smoke Runner (`scripts/k8s-ingress-smoke.mjs`)
```bash
cd tests/e2e
npm run smoke:k8s -- --url https://localhost --allow-insecure
```

Environment variables:
- `E2E_K8S_INGRESS_URL` — target Kubernetes Ingress origin (takes precedence over `E2E_BASE_URL` and `LIVE_TLS_BASE_URL`).
- `E2E_K8S_INGRESS` — set to `true` to enable live Ingress probes, security-header assertions, and authenticated 4-role portal checks.

CLI flags for `scripts/k8s-ingress-smoke.mjs`:
- `--url <origin>` — target Ingress URL (defaults to `E2E_K8S_INGRESS_URL` / `E2E_BASE_URL` / `LIVE_TLS_BASE_URL` / `https://localhost`).
- `--allow-insecure` — accept self-signed local Kind/Minikube TLS certificates.
- `--skip-api` — skip the 5 backend `/api/v1/*/healthz` and `/ws/healthz` probes (frontend-only check).
- `--json` — print machine-readable JSON results.
