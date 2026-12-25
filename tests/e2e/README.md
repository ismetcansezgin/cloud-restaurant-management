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
