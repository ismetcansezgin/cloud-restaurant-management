# Frontend Route Map & Pinned Toolchain

**Owner:** `@Metehan29` (Metehan Karagül)  
**Plan Scope:** Day 01 — Route mapping & Node.js 20+ / TypeScript toolchain pinning  
**Related Requirements:** `US-1..5`, `FR-1..9`, `NFR-1`, `NFR-7`, `NFR-8`, `NFR-12`

---

## 1. Pinned Toolchain (Node.js 20+ / TypeScript)

| Tool / Package | Pinned Baseline | Notes |
| :--- | :--- | :--- |
| **Node.js** | `22.21.0` (`>=20.0.0`) | Pinned in [`.nvmrc`](./.nvmrc) & [`.node-version`](./.node-version) |
| **npm** | `10.9.4` (`>=10.0.0`) | Matches local environment & CI baseline |
| **TypeScript** | `~5.7` (`strict: true`) | Strict mode enabled in Day 02 `tsconfig.json` |
| **Build & Bundler** | Vite `6.x` + `@vitejs/plugin-react` | SPA output served by Nginx (`try_files` fallback) |
| **UI Framework** | React `18.x` + React Router `v6` | Role-based `ProtectedRoute` guards |
| **Styling** | Tailwind CSS `3.4+` | Mobile-first (`/qr/:token`) & tablet (`/waiter`) breakpoints |
| **E2E Testing** | Playwright (`tests/e2e/`) | Desktop + mobile viewport verification (`NFR-12`) |

### Environment Variables Consumed (from `.env.example`)
- `VITE_API_BASE_URL` (default: `https://localhost/api/v1`)
- `VITE_WS_URL` (default: `wss://localhost/ws`)

---

## 2. Frontend Route Map

| Route | Portal / Screen | Allowed Roles | Auth Guard | Primary API Endpoints | WebSocket Subscriptions | Target Device / Viewport |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `/login` | Staff Authentication | Public (redirects if authenticated) | None | `POST /api/v1/auth/login`, `POST /api/v1/auth/refresh`, `POST /api/v1/auth/logout`, `GET /api/v1/auth/me` | None | Desktop, Tablet |
| `/waiter` | Waiter Tablet Floor Plan & Order Entry (`US-1`, `FR-1`, `FR-5`, `NFR-7`, `NFR-8`) | `waiter`, `manager` | `ProtectedRoute` + JWT | `GET /api/v1/tables`, `GET /api/v1/menu`, `POST /api/v1/orders` (`Idempotency-Key`), `PATCH /api/v1/orders/{id}/cancel`, `GET /api/v1/bills/table/{table_id}` | `tenant:{id}:tables` (`table_status_changed`, `stock_updated`), `tenant:{id}:kds` (`order_ready`, `order_cancelled`) | Tablet (`768px–1024px`) & Desktop |
| `/kds` | Kitchen Display System (`US-2`, `FR-3`, `NFR-1`) | `chef`, `manager` | `ProtectedRoute` + JWT | `GET /api/v1/orders/kds`, `PATCH /api/v1/orders/{id}/ready`, `PATCH /api/v1/orders/{id}/delivered` | `tenant:{id}:kds` (`new_order`, `order_ready`, `order_cancelled`) | Kitchen Monitor / Large Tablet |
| `/qr/:token` | Customer QR Self-Ordering (`US-3`, `FR-4`, `NFR-12`) | Anonymous Customer (signed table token) | Signed URL `:token` | `GET /api/v1/qr/{token}/menu`, `POST /api/v1/qr/{token}/orders` (`Idempotency-Key`) | Optional live order status / polling fallback | Mobile (`360px–430px`, iOS Safari / Android Chrome) |
| `/cashier` | Cashier Check Preview & Close Bill (`US-4`, `FR-2`) | `cashier`, `manager` *(close bill: `cashier` only)* | `ProtectedRoute` + JWT | `GET /api/v1/bills/active`, `GET /api/v1/bills/table/{table_id}`, `POST /api/v1/bills/close`, `GET /api/v1/bills/history`, `GET /api/v1/bills/{bill_id}` | `tenant:{id}:tables` (`table_status_changed`), `tenant:{id}:kds` (`order_ready`) | Desktop & Tablet |
| `/manager` | Manager Portal (`US-5`, `FR-7`, `FR-9`, `NFR-11`) | `manager` | `ProtectedRoute` + JWT | `GET/POST/PATCH /api/v1/menu`, `PATCH /api/v1/menu/{id}/stock`, `GET/POST/PATCH /api/v1/tables`, `GET /api/v1/tables/{id}/qr-token`, `POST /api/v1/tables/{id}/qr-token/rotate`, `GET /api/v1/reports/revenue`, `GET /api/v1/audit-logs`, `POST /api/v1/auth/users` | `tenant:{id}:tables` (`stock_updated`, `table_status_changed`) | Desktop & Tablet |

---

## 3. Navigation, Guard & Error Conventions

- **Root `/` Redirect:**
  - Unauthenticated → `/login`
  - Authenticated → default home route by role:
    - `waiter` → `/waiter`
    - `chef` → `/kds`
    - `cashier` → `/cashier`
    - `manager` → `/manager`
- **Role Mismatch (`403` / Unauthorized Route):** Redirect to the user's own role home route with a non-blocking toast message.
- **Invalid/Tampered `/qr/:token`:** Render a dedicated friendly error card (no stack trace or raw token details exposed).
- **Idempotency (`NFR-8`):** Both `/waiter` and `/qr/:token` generate a persistent UUID `Idempotency-Key` per cart submission attempt so double-taps or network retries reuse the same key until the cart succeeds or changes.
- **SPA Routing (`NFR-13`):** Production Nginx must serve `index.html` fallback for all routes above (`/login`, `/waiter`, `/kds`, `/qr/*`, `/cashier`, `/manager`).
