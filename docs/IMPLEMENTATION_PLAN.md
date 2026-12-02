# Implementation Plan (December 3, 2026 – January 5, 2027)

**Project:** Cloud-Based Restaurant Order & Kitchen Management System  
**Window:** December 3, 2026 – January 5, 2027 (**34 Calendar Days**)  
**Target Stack:** Python 3.12 (**FastAPI**, SQLAlchemy 2.0, `asyncpg`, Alembic, Pydantic v2, `argon2-cffi`, PyJWT) · **React + Vite + TypeScript + Tailwind CSS** · **PostgreSQL 16 (RLS)** · **Redis 7 (Pub/Sub, Queue, Cache)** · **Docker Compose** · **Nginx (TLS 1.3 + WSS)** · **Kubernetes (Kind/Minikube)** · `pytest` / Playwright / `k6`

## 1. Objectives & Delivery Scope

Deliver a working, end-to-end multi-tenant SaaS implementation of all specifications defined in [Restaurant_SaaS_Requirements_Analysis.pdf](./presentations/Restaurant_SaaS_Requirements_Analysis.pdf) and [Restaurant_SaaS_Architecture_and_Demo.pdf](./presentations/Restaurant_SaaS_Architecture_and_Demo.pdf):

- **User Stories:** All 5 stories (**US-1** Waiter tablet entry, **US-2** Real-time KDS, **US-3** Customer QR ordering, **US-4** Cashier check & close bill, **US-5** Manager menu/stock/revenue).
- **Functional Requirements:** All 9 functional requirements (**FR-1** through **FR-9**) plus **Scenario 1** (Customer QR Order Flow) and **Scenario 2** (Cashier Bill Closing & Alternative Flows).
- **Non-Functional Requirements:** All 13 non-functional requirements (**NFR-1** through **NFR-13**) backed by automated tests, load benchmarks (`≤ 1 s` order-to-KDS, `100` concurrent restaurants), security/RLS checks, backup/restore (`RTO ≤ 30 min`), chaos failover (`≤ 60 s`), and Kubernetes zero-downtime rolling updates.
- **Deployment Targets:** Single-command local execution via `docker compose up` and verified local Kubernetes manifests (`k8s/`) running on **Kind** or **Minikube**.

---

## 2. Phase Roadmap Overview

| Phase | Days | Dates | Primary Focus | Milestone Gate |
| :--- | :---: | :--- | :--- | :--- |
| **Phase 1: Foundation** | Days 01–05 | Dec 3 – Dec 7, 2026 | Monorepo setup, API/WS contracts, DB schema + RLS, Docker & CI baseline | **M1 (Dec 7):** `docker compose up` + Auth/DB/CI green |
| **Phase 2: Backend & Realtime** | Days 06–13 | Dec 8 – Dec 15, 2026 | Auth, Menu/Stock, Order (atomic stock + idempotency), Realtime GW, Worker, Billing/Reports | **M2 (Dec 15):** Backend API & WS Scenario 1–2 tests pass |
| **Phase 3: Frontend Web Apps** | Days 14–21 | Dec 16 – Dec 23, 2026 | Auth shell, Waiter Tablet, KDS (visual/audio), Customer QR Mobile, Cashier, Manager Dashboard | **M3 (Dec 23):** Full-stack desktop & mobile demo |
| **Phase 4: K8s, Hardening & Tests** | Days 22–29 | Dec 24 – Dec 31, 2026 | Multi-stage Docker, K8s (Ingress TLS 1.3, HPA, RollingUpdate), Load/Chaos/Security/Usability | **M4 (Dec 31):** Feature Freeze & NFR benchmarks |
| **Phase 5: Buffer, Docs & Delivery** | Days 30–34 | Jan 1 – Jan 5, 2027 | New Year buffer, Playwright E2E regression, docs sync, demo video, clean-machine check | **Final (Jan 5):** `v1.0.0` tag & final presentation |

```mermaid
flowchart LR
    P1["Phase 1: Foundation<br/>Dec 3–7 (Days 1–5)"] --> M1(("M1 Gate<br/>Dec 7"))
    M1 --> P2["Phase 2: Backend & Realtime<br/>Dec 8–15 (Days 6–13)"]
    P2 --> M2(("M2 Gate<br/>Dec 15"))
    M2 --> P3["Phase 3: Frontend Apps<br/>Dec 16–23 (Days 14–21)"]
    P3 --> M3(("M3 Gate<br/>Dec 23"))
    M3 --> P4["Phase 4: K8s & NFR Tests<br/>Dec 24–31 (Days 22–29)"]
    P4 --> M4(("M4 Freeze<br/>Dec 31"))
    M4 --> P5["Phase 5: Buffer, E2E & Demo<br/>Jan 1–5 (Days 30–34)"]
    P5 --> FIN(("Final Delivery<br/>Jan 5"))
```

---

## 3. Target Repository & Service Architecture

### Planned Directory Tree

```text
.
├── .github/workflows/ci.yml
├── docker-compose.yml
├── README.md
├── RESPONSIBILITIES.md
├── docs/
│   ├── IMPLEMENTATION_PLAN.md
│   ├── api-contract.md
│   └── presentations/
├── infra/
│   └── nginx/                      # TLS 1.3 reverse proxy + WSS upgrade
├── k8s/
│   ├── base/                       # Namespace, ConfigMaps, Secrets, Deployments, Services, StatefulSets
│   └── overlays/local/             # Kind/Minikube Ingress (TLS 1.3), HPA, PDB, Backup CronJob
├── services/
│   ├── shared/                     # Async DB session + RLS context, JWT/RBAC, Redis client, Audit log
│   ├── auth-service/               # Port 8001: Login, RBAC, Argon2id, signed QR tokens
│   ├── menu-stock-service/         # Port 8002: Menu CRUD, Table Plan, Stock mgmt, Redis menu cache
│   ├── order-service/              # Port 8003: Waiter & QR orders, idempotency, atomic stock reserve, KDS actions
│   ├── billing-reports-service/    # Port 8004: Bill check calculation, Close Bill, Revenue reports, Audit export
│   ├── realtime-gateway/           # Port 8005: WebSocket server + Redis Pub/Sub subscriber
│   └── stock-worker/               # Background daemon consuming queue:stock_deduction
├── frontend/                       # React + Vite + TypeScript + Tailwind CSS (Waiter, KDS, QR, Cashier, Manager)
└── tests/
    ├── integration/                # API, WebSocket, RLS multi-tenant isolation tests
    ├── e2e/                        # Playwright browser E2E suite
    └── load/                       # k6 / Locust latency & 100-tenant concurrency benchmarks
```

### Core Service & Channel Contracts

| Component | Internal Port | External Prefix | Core Responsibilities |
| :--- | :---: | :--- | :--- |
| `auth-service` | `8001` | `/api/v1/auth` | JWT issue/refresh, Argon2id verification, RBAC (`waiter`, `chef`, `cashier`, `manager`), signed QR table tokens |
| `menu-stock-service` | `8002` | `/api/v1/menu`, `/api/v1/tables` | Menu items & pricing, live stock status, table layout, QR generation, Redis menu cache |
| `order-service` | `8003` | `/api/v1/orders`, `/api/v1/qr` | Waiter & QR order creation (`Idempotency-Key`), atomic stock check/reservation, KDS FIFO queue, `ready`/`delivered`/`cancel` |
| `billing-reports-service` | `8004` | `/api/v1/bills`, `/api/v1/reports` | Itemized check + tax/KDV calculation, close bill (`Empty` table transition), date-range revenue & items-sold reports |
| `realtime-gateway` | `8005` | `/ws` | Authenticated WSS connections partitioned by `tenant:{id}:kds` and `tenant:{id}:tables` |
| `stock-worker` | `—` | `—` | Consumes Redis `queue:stock_deduction`, writes stock ledger audit entries, emits sold-out/low-stock events |

- **Redis Pub/Sub Channels:** `tenant:{tenant_id}:kds` (`new_order`, `order_ready`, `order_cancelled`) and `tenant:{tenant_id}:tables` (`table_status_changed`, `stock_updated`).
- **Redis Job Queue:** `queue:stock_deduction` (LPUSH by `order-service`, BRPOP/BLMOVE by `stock-worker`, dead-letter `queue:stock_deduction:dlq`).

---

## 4. Team Ownership & Git Collaboration Workflow

### Member Ownership Matrix

| Member | GitHub | Owned Modules & Directories | Owned Requirements |
| :--- | :--- | :--- | :--- |
| **Aydın Güler** | `@aydin-eng` | `docker-compose.yml`, `infra/nginx/`, `k8s/`, `.github/workflows/`, `services/billing-reports-service/`, demo video | **FR-2**, **FR-9**, **NFR-3**, **NFR-5**, **NFR-9**, **NFR-13** |
| **İsmet Can Sezgin** | `@ismetcansezgin` | `services/order-service/`, `services/realtime-gateway/`, `services/stock-worker/`, `tests/load/`, chaos failover tests | **FR-1**, **FR-3**, **FR-4**, **FR-5**, **FR-6** (atomic), **NFR-1**, **NFR-2**, **NFR-6**, **NFR-8** |
| **Engin Deniz Yazar** | `@Nizco07` | `services/shared/`, `services/auth-service/`, `services/menu-stock-service/`, DB migrations/RLS, `tests/integration/` security | **FR-6** (stock mgmt), **FR-7**, **FR-8**, **NFR-4**, **NFR-10**, **NFR-11** |
| **Metehan Karagül** | `@Metehan29` | `frontend/` (Waiter Tablet, KDS, Customer QR, Cashier, Manager UIs), `tests/e2e/` (Playwright) | **US-1..5 UI**, **NFR-7**, **NFR-12** |

### Git Workflow & Daily Rules

- **Branches:**
  - `main`: Protected integration branch; always green in CI, updated via milestone PRs from `dev` (or hotfixes).
  - `dev`: Active integration branch where completed daily/feature PRs land.
  - Feature branches: `feat/<handle-or-short-name>/<topic>` (e.g., `feat/ismet/order-idempotency`, `feat/metehan/kds-board`).
- **Commit Convention:** Use Conventional Commits (`feat:`, `fix:`, `test:`, `infra:`, `docs:`).
- **PR & Review Rule:** Every PR targeting `dev` requires passing CI and at least **1 teammate review**; cross-service contract changes must be announced in the group chat before merging.
- **Daily 10-Minute Async Sync (21:30 TRT):** Post 3 lines in group chat — *Done today*, *Working on tomorrow*, *Blockers / API dependencies*.

---

## 5. Detailed Day-by-Day Implementation Schedule (Day 01 – Day 34)

### Phase 1: Foundation, Contracts & Database (Dec 3 – Dec 7)

#### Day 01 — Thu, Dec 3, 2026
- **Goal:** Lock monorepo layout, branch structure, toolchain versions, and freeze REST + WebSocket API contracts.
- **Related IDs:** All `US-1..5`, `FR-1..9`
- **Tasks:**
  - `@aydin-eng`: Create `dev` branch, configure branch protection guidelines, scaffold root folders (`services/`, `frontend/`, `infra/`, `k8s/`, `tests/`) and `.env.example`.
  - `@ismetcansezgin`: Author `docs/api-contract.md` defining Order, QR Order, KDS (`ready`/`delivered`/`cancel`), WebSocket event payloads, and `Idempotency-Key` headers.
  - `@Nizco07`: Define Auth, RBAC, Menu, Table Plan, and Stock API schemas plus PostgreSQL multi-tenant RLS strategy in `docs/api-contract.md`; pin Python 3.12 (`pyproject.toml` / `requirements.txt`).
  - `@Metehan29`: Define Billing/Reports API expectations with `@aydin-eng`, map frontend routes (`/login`, `/waiter`, `/kds`, `/qr/:token`, `/cashier`, `/manager`), and pin Node.js 20+ / TypeScript toolchain.
- **Definition of Done:** `docs/api-contract.md` reviewed and approved by all 4 members; `dev` branch pushed with clean scaffolding.

#### Day 02 — Fri, Dec 4, 2026
- **Goal:** Stand up local infrastructure (`docker-compose.yml` + Nginx TLS 1.3) and core PostgreSQL schema.
- **Related IDs:** `NFR-4`, `NFR-5`, `NFR-8`, `NFR-11`
- **Tasks:**
  - `@aydin-eng`: Build `docker-compose.yml` (PostgreSQL 16, Redis 7, Nginx reverse proxy) and `infra/nginx/nginx.conf` with local self-signed TLS 1.3 cert + WebSocket upgrade rules.
  - `@Nizco07`: Create Alembic setup and initial SQLAlchemy 2.0 models (`tenants`, `users`, `tables`, `menu_items`, `orders`, `order_items`, `bills`, `audit_logs`, `idempotency_keys`) with `tenant_id` foreign keys and relational constraints.
  - `@ismetcansezgin`: Review `orders`, `order_items`, `idempotency_keys`, and `tables` indexes/constraints to guarantee duplicate-order prevention (NFR-8) and FIFO KDS sorting.
  - `@Metehan29`: Initialize `frontend/` with Vite + React + TypeScript + Tailwind CSS and verify `npm run build` locally.
- **Definition of Done:** `docker compose up -d postgres redis nginx` starts cleanly and Alembic applies `001_initial_schema` with zero errors.

#### Day 03 — Sat, Dec 5, 2026
- **Goal:** Enforce PostgreSQL Row-Level Security (RLS) and implement `services/shared/` core library + Frontend base shell.
- **Related IDs:** `FR-8`, `NFR-4`, `NFR-11`
- **Tasks:**
  - `@Nizco07`: Add Alembic migration `002_rls_policies` enabling PostgreSQL RLS (`app.tenant_id` session variable) on all tenant-scoped tables; implement `services/shared/` (async DB dependency setting `SET LOCAL app.tenant_id`, JWT decoder, RBAC dependency).
  - `@ismetcansezgin`: Add shared Redis client (async pool + Pub/Sub + queue helpers) and structured JSON audit logger (`audit_logs` writer) to `services/shared/`.
  - `@aydin-eng`: Create base `Dockerfile.base` / shared service runner template and verify Nginx routes `/api/v1/*` and `/ws` cleanly to upstream placeholders.
  - `@Metehan29`: Set up `frontend/` React Router v6, Tailwind theme tokens (dark/light contrast + color-coded table badges), and Axios/Fetch API client with `Authorization` header + error interceptor.
- **Definition of Done:** Unit test confirms `SET LOCAL app.tenant_id` hides Tenant B rows from Tenant A; `frontend/` renders layout shell.

#### Day 04 — Sun, Dec 6, 2026
- **Goal:** Build deterministic database seed script, `auth-service` skeleton, and Frontend login page.
- **Related IDs:** `FR-8`, `NFR-4`
- **Tasks:**
  - `@Nizco07`: Implement `scripts/seed.py` (2 demo restaurants/tenants, 4 staff users per tenant using Argon2id, 12 tables, 15 menu items with varied stock including 1 sold-out item) and scaffold `services/auth-service/`.
  - `@ismetcansezgin`: Scaffold `services/order-service/` and `services/realtime-gateway/` FastAPI apps with `/healthz` and shared dependency wiring.
  - `@aydin-eng`: Scaffold `services/billing-reports-service/` FastAPI app and wire all backend service containers into `docker-compose.yml`.
  - `@Metehan29`: Build Frontend `/login` screen (tenant selector or restaurant slug + email/password + inline error display) and role redirect logic.
- **Definition of Done:** Seed script populates both tenants repeatably; all backend containers respond `200 OK` on `/healthz`.

#### Day 05 — Mon, Dec 7, 2026 — Milestone 1 Gate
- **Goal:** Verify single-command local stack startup and green GitHub Actions CI pipeline.
- **Related IDs:** `FR-8`, `NFR-5`, `NFR-13`
- **Tasks:**
  - `@aydin-eng`: Create `.github/workflows/ci.yml` running `ruff` lint, `pytest` unit suite, and `frontend` TypeScript check + production build on every push/PR.
  - `@Nizco07`: Complete `auth-service` `/api/v1/auth/login` smoke endpoint and verify seed credentials work over HTTPS via Nginx.
  - `@ismetcansezgin`: Write smoke integration test confirming Docker Compose network connectivity (Postgres + Redis + Auth + Order `/healthz`).
  - `@Metehan29`: Connect Frontend `/login` to live `POST /api/v1/auth/login` over Nginx TLS and verify role-based placeholder route transitions.
- **Definition of Done (M1 Gate):** `docker compose up --build` starts the full baseline stack in one command, login works end-to-end, CI passes on `main`.

---

### Phase 2: Core Backend Microservices & Realtime Pipeline (Dec 8 – Dec 15)

#### Day 06 — Tue, Dec 8, 2026
- **Goal:** Complete `auth-service` (Argon2id + RBAC + KVKK minimization) and start `menu-stock-service` menu CRUD.
- **Related IDs:** `FR-7`, `FR-8`, `NFR-4`, `NFR-10`
- **Tasks:**
  - `@Nizco07`: Finalize `auth-service` (`POST /login`, `POST /refresh`, `GET /me`, `POST /users` Manager-only, Argon2id hashing, failed-login 401 + rate-limit counter, PII minimization).
  - `@aydin-eng`: Add `menu-stock-service` & `billing-reports-service` Nginx upstreams and shared test fixtures (`conftest.py` with isolated test DB).
  - `@ismetcansezgin`: Write `order-service` Pydantic schemas (`OrderCreate`, `OrderItemIn`, `OrderOut`) and `Idempotency-Key` middleware skeleton.
  - `@Metehan29`: Build reusable Frontend UI primitives (Modal, Toast, Badge, TableGrid skeleton, Loading/Error states) and TypeScript types matching `docs/api-contract.md`.
- **Definition of Done:** `auth-service` unit & API tests pass for all 4 roles, failed login rejections, and cross-tenant token denial.

#### Day 07 — Wed, Dec 9, 2026
- **Goal:** Finish `menu-stock-service` (Menu, Table Plan, Stock, QR Tokens, Redis Cache) and Order idempotency storage.
- **Related IDs:** `FR-4`, `FR-6`, `FR-7`, `NFR-8`
- **Tasks:**
  - `@Nizco07`: Implement `menu-stock-service` endpoints (`GET/POST/PATCH /menu`, `PATCH /menu/{id}/stock`, `GET/POST/PATCH /tables`, `GET /tables/{id}/qr-token` HMAC/JWT signed table token) with Redis cache + invalidation on update.
  - `@ismetcansezgin`: Implement `POST /api/v1/orders` request validation and PostgreSQL `idempotency_keys` lock/replay logic so retries/double-taps return the original `201` order without duplicating rows (NFR-8).
  - `@aydin-eng`: Design `bills` and `bill_items` tax/subtotal calculation domain module in `billing-reports-service`.
  - `@Metehan29`: Build Frontend `AuthContext` + `ProtectedRoute` wrapper enforcing role access per screen.
- **Definition of Done:** Manager can create/update menu & stock and generate QR tokens; duplicate `Idempotency-Key` returns cached response without duplicate DB insert.

#### Day 08 — Thu, Dec 10, 2026
- **Goal:** Implement `order-service` core transaction: atomic stock reservation, order save, table status update, and Redis events.
- **Related IDs:** `FR-1`, `FR-5`, `FR-6`, `NFR-1`, `NFR-8`, `NFR-11`
- **Tasks:**
  - `@ismetcansezgin`: Implement atomic conditional stock reservation (`UPDATE menu_items SET stock_qty = stock_qty - :qty WHERE id = :id AND tenant_id = :tid AND stock_qty >= :qty`) inside order DB transaction; return `400 {"detail": "This item is currently sold out"}` on zero stock; persist order + `order_items`; set table status to `awaiting_order` (Yellow); publish `new_order` & `table_status_changed` to Redis Pub/Sub; push job to `queue:stock_deduction`; write `ORDER_CREATED` audit log.
  - `@Nizco07`: Add concurrent stock-depletion & RLS integration tests targeting `menu-stock-service` + `order-service`.
  - `@aydin-eng`: Implement `GET /api/v1/bills/table/{table_id}` preview endpoint in `billing-reports-service` reading live unpaid orders.
  - `@Metehan29`: Implement Frontend `useWebSocket` hook with JWT query/header auth, exponential backoff reconnect, and event subscription map.
- **Definition of Done:** Creating an order atomically decrements/reserves stock, blocks sold-out items with exact error text, and publishes Redis events in `< 50 ms` locally.

#### Day 09 — Fri, Dec 11, 2026
- **Goal:** Build `realtime-gateway` WebSocket server bridging Redis Pub/Sub to tenant-isolated client rooms.
- **Related IDs:** `FR-3`, `FR-5`, `NFR-1`
- **Tasks:**
  - `@ismetcansezgin`: Implement `realtime-gateway` WebSocket endpoint (`/ws`) authenticating staff JWTs, subscribing to `tenant:{tenant_id}:kds` and `tenant:{tenant_id}:tables`, fanning out `new_order`, `order_ready`, `order_cancelled`, `table_status_changed`, and `stock_updated` events, plus ping/pong keepalive.
  - `@Nizco07`: Write multi-tenant WebSocket isolation test proving Tenant A events never leak to Tenant B sockets.
  - `@aydin-eng`: Verify Nginx WSS (`TLS 1.3` proxy upgrade) passes WebSocket frames cleanly without timeout drops.
  - `@Metehan29`: Build an internal WebSocket debug/test harness in Frontend dev mode to verify live event reception from `realtime-gateway`.
- **Definition of Done:** `POST /orders` triggers live WebSocket delivery to subscribed KDS & Waiter clients in `≪ 1 s` with strict tenant room isolation.

#### Day 10 — Sat, Dec 12, 2026
- **Goal:** Build `stock-worker` async consumer and complete `order-service` KDS + cancellation lifecycle.
- **Related IDs:** `FR-3`, `FR-5`, `FR-6`, `NFR-8`, `NFR-11`
- **Tasks:**
  - `@ismetcansezgin`: Implement `services/stock-worker/worker.py` (consumes `queue:stock_deduction`, records idempotent stock-ledger deductions, invalidates Redis menu cache, publishes `stock_updated` when item hits 0, moves poison jobs to DLQ) AND implement KDS endpoints in `order-service`: `GET /api/v1/orders/kds` (FIFO), `PATCH /api/v1/orders/{id}/ready` (Chef only, publishes `order_ready` + updates table status when all orders ready), `PATCH /api/v1/orders/{id}/delivered`, and `PATCH /api/v1/orders/{id}/cancel` (restores stock + `ORDER_CANCELLED` audit log).
  - `@Nizco07`: Implement `GET /api/v1/audit-logs` (Manager-only query endpoint) and verify `ORDER_CREATED`, `ORDER_READY`, and `ORDER_CANCELLED` log entries.
  - `@aydin-eng`: Add `stock-worker` service container to `docker-compose.yml` with restart policy and Redis health dependency.
  - `@Metehan29`: Build Waiter Tablet Table Plan visual grid component (Green `Empty`, Blue `Occupied`, Yellow `Awaiting Order`) ready for API binding.
- **Definition of Done:** Chef marking an order `Ready` updates KDS list and pushes live notification to Waiter sockets; cancelled orders restore stock and log audit records.

#### Day 11 — Sun, Dec 13, 2026
- **Goal:** Implement Customer QR ordering flow (`FR-4`) and Cashier digital check calculation (`FR-2`).
- **Related IDs:** `FR-2`, `FR-4`, `US-3`, `US-4`
- **Tasks:**
  - `@ismetcansezgin`: Implement `GET /api/v1/qr/{token}/menu` and `POST /api/v1/qr/{token}/orders` in `order-service` (validates signed table token, checks stock, creates order with `source="qr"`, publishes `new_order` to KDS & `Awaiting Order` Yellow to Waiter tablets — Scenario 1).
  - `@aydin-eng`: Implement `billing-reports-service` check generation preview (`GET /api/v1/bills/active`, `GET /api/v1/bills/table/{table_id}`) computing item subtotals, tax breakdown, and grand total.
  - `@Nizco07`: Add rate-limiting / abuse protection and token expiry/signature tests for `qr/{token}` endpoints.
  - `@Metehan29`: Build Customer QR Mobile Menu layout & Cart drawer component (mobile-first responsive design).
- **Definition of Done:** Scanning/calling a valid QR token places a real order that reaches `realtime-gateway` KDS channel; Cashier API returns exact itemized tax + total.

#### Day 12 — Mon, Dec 14, 2026
- **Goal:** Complete `billing-reports-service` Close Bill flow (Scenario 2 + Alt Flows A & B) and Manager Revenue Reports (`FR-9`).
- **Related IDs:** `FR-2`, `FR-9`, `NFR-11`, `US-4`, `US-5`
- **Tasks:**
  - `@aydin-eng`: Implement `POST /api/v1/bills/close` (enforces Cashier role — Alt Flow B; rejects tables with unpaid orders not in `Ready`/`Delivered` with clear warning — Alt Flow A; persists closed bill, marks orders `paid`, sets table status to `Empty`, publishes `table_status_changed`, writes `BILL_CLOSED` audit log) + `GET /api/v1/reports/revenue?from=...&to=...` (total revenue, check count, top items sold — FR-9).
  - `@ismetcansezgin`: Ensure `order-service` / `billing-reports-service` status transitions are transactionally safe if two cashiers click "Close Bill" simultaneously.
  - `@Nizco07`: Write integration tests verifying Scenario 2 Main Flow + Alternative Flows A & B and revenue consistency across closed checks.
  - `@Metehan29`: Build KDS Ticket Card & Audio Alert utility (Web Audio API chime with mute/unmute toggle).
- **Definition of Done:** Scenario 2 Main Flow and Alt Flows A/B pass automated API tests; revenue report totals match closed bills to the cent.

#### Day 13 — Tue, Dec 15, 2026 — Milestone 2 Gate
- **Goal:** Run full backend integration suite (Scenarios 1 & 2, WebSocket, RLS isolation) and merge `dev` → `main`.
- **Related IDs:** All `FR-1..9`, `NFR-1`, `NFR-4`, `NFR-8`, `NFR-11`
- **Tasks:**
  - `@ismetcansezgin`: Write and run `tests/integration/test_scenarios_e2e.py` exercising Waiter order + QR order → KDS WebSocket → Mark Ready → Cashier Close Bill → Revenue Report.
  - `@Nizco07`: Run cross-tenant RLS penetration suite (`tests/integration/test_tenant_isolation.py`) verifying zero data leakage across REST & WebSocket.
  - `@aydin-eng`: Ensure all 6 backend services + Postgres + Redis + Nginx pass CI and run cleanly via `docker compose up`.
  - `@Metehan29`: Smoke-test all live backend endpoints from Frontend API client and freeze any minor UI DTO adjustments.
- **Definition of Done (M2 Gate):** 100% of backend integration & tenant-isolation tests pass in CI; `dev` merged into `main`.

---

### Phase 3: Frontend Web Applications (Dec 16 – Dec 23)

#### Day 14 — Wed, Dec 16, 2026
- **Goal:** Complete Frontend authentication, navigation shell, WebSocket state store, and shared toast notifications.
- **Related IDs:** `FR-8`, `NFR-7`, `NFR-12`
- **Tasks:**
  - `@Metehan29`: Connect Login/Logout/Token refresh, role-specific navigation bars, global Toast notification banner, and `useWebSocket` live connection indicator.
  - `@ismetcansezgin`: Support CORS, WebSocket reconnect edge cases, and add initial snapshot endpoints if UI reconnect needs state resync.
  - `@Nizco07`: Verify Auth error messages match `FR-8` and test invalid/expired JWT handling with Frontend.
  - `@aydin-eng`: Configure Nginx static/Vite dev proxy so all Frontend API & WSS calls share one origin (`https://localhost`).
- **Definition of Done:** Users log in as Waiter, Chef, Cashier, or Manager and land on their exact role dashboard with active WebSocket badge.

#### Day 15 — Thu, Dec 17, 2026
- **Goal:** Build Waiter Tablet UI Part 1 — Live Color-Coded Table Floor Plan (`FR-5`).
- **Related IDs:** `FR-5`, `US-1`, `NFR-7`
- **Tasks:**
  - `@Metehan29`: Implement `/waiter` Table Grid showing each table's number, capacity, active bill preview, and color status (`Empty` = Green, `Occupied` = Blue, `Awaiting Order` = Yellow) updating live via WebSocket without page refresh.
  - `@ismetcansezgin`: Test multi-tab synchronization (`table_status_changed`) when orders are placed or bills closed.
  - `@Nizco07`: Verify `GET /api/v1/tables` returns clean state & QR links per table.
  - `@aydin-eng`: Assist with tablet/mobile viewport CSS testing (iPad/Android tablet breakpoints).
- **Definition of Done:** Two browser tabs logged in as Waiters reflect table color changes instantly (`< 1 s`) without reloading.

#### Day 16 — Fri, Dec 18, 2026
- **Goal:** Build Waiter Tablet UI Part 2 — Order Entry, Sold-Out Guard, Idempotent Submit & Ready Alerts (`FR-1`, `US-1`).
- **Related IDs:** `FR-1`, `FR-6`, `US-1`, `NFR-7`, `NFR-8`
- **Tasks:**
  - `@Metehan29`: Implement Waiter Order Drawer (category tabs, search, item notes/qty, disabled sold-out items with *"This item is currently sold out"* feedback, persistent `Idempotency-Key` per cart session so double-tap never duplicates, *"Order sent to kitchen"* confirmation, and live *"Table X order is Ready"* banner).
  - `@ismetcansezgin`: Verify `400` out-of-stock responses and `order_ready` WebSocket events integrate seamlessly with Waiter UI.
  - `@Nizco07`: Confirm live `stock_updated` events refresh Waiter menu availability in real time.
  - `@aydin-eng`: Verify table order totals appear immediately in Cashier pending-bills view.
- **Definition of Done:** A new user can select a table, add items, and submit an order in `< 30 s` (`NFR-7`), and double-clicking Confirm creates only 1 order.

#### Day 17 — Sat, Dec 19, 2026
- **Goal:** Build Kitchen Display System (KDS) UI (`FR-3`, `US-2`).
- **Related IDs:** `FR-3`, `US-2`, `NFR-1`
- **Tasks:**
  - `@Metehan29`: Implement `/kds` screen: strict FIFO chronological order cards, table badge + order source (`Waiter` / `QR`), live elapsed timer, visual pulse + Web Audio chime on `new_order`, one-click *"Mark Ready"* button removing the card and triggering Waiter notification.
  - `@ismetcansezgin`: Measure browser-to-browser timestamp delta (`order_created` → KDS render) and optimize WebSocket payload size.
  - `@Nizco07`: Verify Chef role cannot access Waiter/Cashier/Manager endpoints (`403 Forbidden`).
  - `@aydin-eng`: Test audio/visual browser autoplay unlock banner ("Enable Kitchen Sound Alerts") on Chrome/Edge.
- **Definition of Done:** Confirmed Waiter or QR orders appear on KDS with chime + visual alert in `< 1 s`; clicking *"Mark Ready"* clears ticket and alerts Waiter.

#### Day 18 — Sun, Dec 20, 2026
- **Goal:** Build Customer QR Self-Ordering Mobile Web UI (`FR-4`, `US-3`, `NFR-12`).
- **Related IDs:** `FR-4`, `FR-6`, `US-3`, `NFR-10`, `NFR-12`
- **Tasks:**
  - `@Metehan29`: Implement `/qr/:token` zero-login mobile web page: restaurant & table header, category menu, sold-out items blocked with *"This item is currently sold out"*, cart summary, *"Confirm Order"* button showing *"Your order has been sent to the kitchen"*, plus live order status view for the customer.
  - `@ismetcansezgin`: Test Scenario 1 end-to-end from mobile emulation: QR submit → KDS ticket → Waiter Table 5 turns Yellow.
  - `@Nizco07`: Verify invalid/tampered QR tokens display a friendly error page instead of leaking stack traces.
  - `@aydin-eng`: Verify mobile LAN access (`https://<local-ip>/qr/:token`) works from real iOS Safari / Android Chrome browsers with zero app install.
- **Definition of Done:** Mobile Safari/Chrome renders `/qr/:token` cleanly with no horizontal overflow; Scenario 1 succeeds end-to-end.

#### Day 19 — Mon, Dec 21, 2026
- **Goal:** Build Cashier Portal (`FR-2`, `US-4`, Scenario 2).
- **Related IDs:** `FR-2`, `US-4`, `NFR-8`, `NFR-11`
- **Tasks:**
  - `@Metehan29`: Implement `/cashier` dashboard: table list with open bill amounts, itemized digital check breakdown (items, subtotal, tax, grand total), *"Close Bill"* button with payment method selector (`Cash` / `Card`), warning alert if any table order is not yet `Ready`/`Delivered` (Scenario 2 Alt Flow A), and printable check modal.
  - `@aydin-eng`: Test edge cases (multiple orders merged onto one table check, partial ready orders blocking close, closed bill history list).
  - `@ismetcansezgin`: Verify closing a bill emits `table_status_changed` turning the table `Empty` (Green) on all Waiter tablets immediately.
  - `@Nizco07`: Verify `BILL_CLOSED` audit log captures cashier `user_id`, `tenant_id`, timestamp, and total.
- **Definition of Done:** Scenario 2 Main Flow and Alternative Flow A work cleanly in the browser and reset table status to `Empty`.

#### Day 20 — Tue, Dec 22, 2026
- **Goal:** Build Restaurant Manager Dashboard (`FR-7`, `FR-9`, `US-5`).
- **Related IDs:** `FR-7`, `FR-9`, `US-5`, `NFR-11`
- **Tasks:**
  - `@Metehan29`: Implement `/manager` portal with 3 tabs: (1) **Menu & Stock** (add/edit/toggle items, instant stock update), (2) **Tables & QR Codes** (add/rename tables + render/download printable QR code per table), (3) **Revenue & Audit** (date-range picker, total revenue KPIs, top-selling items chart/table, audit log viewer).
  - `@aydin-eng`: Verify Manager revenue chart totals match `billing-reports-service` SQL queries across multi-day seeded test data.
  - `@Nizco07`: Test instant propagation of Manager price/stock edits into Waiter and Customer QR views.
  - `@ismetcansezgin`: Verify Manager can view live stock updates after `stock-worker` deductions.
- **Definition of Done:** Manager adds a menu item, updates stock, generates a printable table QR, and views accurate date-range revenue reports.

#### Day 21 — Wed, Dec 23, 2026 — Milestone 3 Gate
- **Goal:** Full-stack walkthrough of all 5 User Stories across desktop and mobile devices; triage bugs and merge `dev` → `main`.
- **Related IDs:** `US-1..5`, `FR-1..9`, `NFR-12`
- **Tasks:**
  - All 4 members: Conduct full-stack live dry run (Waiter order + Customer QR scan from smartphone → KDS chime + Mark Ready → Cashier Close Bill → Manager Revenue Report).
  - `@Metehan29`: Fix responsive/CSS issues found on iOS Safari & Android Chrome viewports (`NFR-12`).
  - `@ismetcansezgin` & `@Nizco07` & `@aydin-eng`: Resolve any API/WebSocket edge-case bugs discovered during live walkthrough.
- **Definition of Done (M3 Gate):** Complete full-stack app works smoothly end-to-end on desktop and mobile browsers; `dev` merged into `main`.

---

### Phase 4: Kubernetes, Hardening & NFR Verification (Dec 24 – Dec 31)

#### Day 22 — Thu, Dec 24, 2026
- **Goal:** Harden production Docker images and standardize Kubernetes health probes across all services.
- **Related IDs:** `NFR-3`, `NFR-6`, `NFR-13`
- **Tasks:**
  - `@aydin-eng`: Convert all service Dockerfiles to slim multi-stage builds running as non-root users; add Nginx production build stage for `frontend/`.
  - `@ismetcansezgin`: Add deep `/readyz` checks (verifying PostgreSQL `SELECT 1` + Redis `PING`) alongside lightweight `/healthz` on `order-service`, `realtime-gateway`, and `stock-worker` heartbeat file/probe.
  - `@Nizco07`: Add `/readyz` checks to `auth-service` and `menu-stock-service`; strip debug flags and validate `.env` secret handling.
  - `@Metehan29`: Verify `frontend` production Nginx bundle handles SPA fallback routes (`/waiter`, `/kds`, `/qr/:token`, `/cashier`, `/manager`) cleanly.
- **Definition of Done:** All 7 containers build cleanly as non-root production images and pass `/healthz` + `/readyz` checks.

#### Day 23 — Fri, Dec 25, 2026
- **Goal:** Author Kubernetes base manifests (`k8s/base/`) for all microservices, frontend, PostgreSQL, and Redis.
- **Related IDs:** `NFR-2`, `NFR-3`, `NFR-13`
- **Tasks:**
  - `@aydin-eng`: Write `k8s/base/` manifests (Namespace `restaurant-saas`, ConfigMaps, Secrets template, StatefulSets + PVCs for PostgreSQL & Redis, ClusterIP Services, Deployments for all 6 services + Frontend).
  - `@ismetcansezgin`: Configure `order-service` and `realtime-gateway` graceful shutdown (`preStop` / WebSocket close drain) and `terminationGracePeriodSeconds` so zero confirmed orders drop during restarts (`NFR-6`).
  - `@Nizco07`: Create K8s Job manifest to run Alembic migrations + optional demo seed cleanly on cluster bootstrap.
  - `@Metehan29`: Write initial Playwright test project setup under `tests/e2e/` while K8s manifests are assembled.
- **Definition of Done:** `kubectl apply -k k8s/base/` passes schema validation (`kubectl --dry-run=client`) with zero warnings.

#### Day 24 — Sat, Dec 26, 2026
- **Goal:** Configure Kubernetes Ingress (TLS 1.3), HPA auto-scaling, RollingUpdate zero-downtime strategy, and PodDisruptionBudgets.
- **Related IDs:** `NFR-2`, `NFR-5`, `NFR-6`, `NFR-13`
- **Tasks:**
  - `@aydin-eng`: Create `k8s/overlays/local/` manifests: NGINX Ingress configured for **TLS 1.3** (`HTTPS` + `WSS`, `NFR-5`), `HorizontalPodAutoscaler` (`minReplicas: 2`, `maxReplicas: 10`, CPU 70% target for `order-service` & `realtime-gateway`, `NFR-2`), `RollingUpdate` (`maxUnavailable: 0`, `maxSurge: 1`, `NFR-13`), and `PodDisruptionBudget`.
  - `@ismetcansezgin`: Verify `realtime-gateway` scales horizontally to multiple pods without split-brain (Redis Pub/Sub broadcasts to all pods!).
  - `@Nizco07`: Verify multi-replica `auth-service` and `menu-stock-service` stateless operation (shared Redis cache + Postgres RLS).
  - `@Metehan29`: Add automated E2E helper fixtures for logging in as each role and seeding test tables.
- **Definition of Done:** `k8s/overlays/local/` manifests render cleanly via `kustomize` / `kubectl kustomize` with TLS 1.3, HPA, and zero-downtime RollingUpdate specs.

#### Day 25 — Sun, Dec 27, 2026
- **Goal:** Deploy full stack onto local **Kind / Minikube** cluster and execute Rolling Update & Chaos Failover tests (`NFR-6`, `NFR-13`).
- **Related IDs:** `NFR-3`, `NFR-6`, `NFR-13`
- **Tasks:**
  - `@aydin-eng`: Bootstrap local Kind/Minikube cluster (with Ingress controller + metrics-server), load built images, deploy `k8s/overlays/local/`, and execute live `kubectl set image` rolling update while polling `/api/v1/menu` to prove **zero downtime** (`NFR-13`).
  - `@ismetcansezgin`: Execute **Chaos Failover Test** (`kubectl delete pod` on active `order-service` & `realtime-gateway` pods during active order stream) and measure recovery time (`≤ 60 s`) and zero lost confirmed orders (`NFR-6`).
  - `@Nizco07`: Verify TLS 1.3 negotiation on Ingress using `openssl s_client -tls1_3` (`NFR-5`).
  - `@Metehan29`: Run Frontend smoke check against the Kubernetes Ingress endpoint.
- **Definition of Done:** Cluster runs all pods `Ready`; rolling update produces 0 failed HTTP requests; pod kill recovers in `< 60 s` with 0 lost orders; evidence saved in `tests/load/k8s-verification.md`.

#### Day 26 — Mon, Dec 28, 2026
- **Goal:** Implement & drill PostgreSQL Backup/Recovery (`NFR-9`) and verify KVKK + 12-month Audit Log compliance (`NFR-10`, `NFR-11`).
- **Related IDs:** `NFR-9`, `NFR-10`, `NFR-11`
- **Tasks:**
  - `@aydin-eng`: Write PostgreSQL backup & restore scripts (`scripts/backup_pg.sh`, `scripts/restore_pg.sh`) + K8s `CronJob`s (hourly WAL/incremental + daily `pg_dump` full backup) and run a timed restore drill proving `RTO ≤ 30 min` (`NFR-9`).
  - `@Nizco07`: Finalize KVKK compliance documentation (`docs/kvkk-compliance.md` — data minimization, retention, deletion/anonymization endpoint for staff records) + verify `audit_logs` 12-month retention policy & JSON/CSV export (`NFR-10`, `NFR-11`).
  - `@ismetcansezgin`: Verify restored database preserves referential integrity across `orders`, `order_items`, `bills`, and `idempotency_keys`.
  - `@Metehan29`: Add Manager Audit Log filter & CSV export button in `/manager` UI.
- **Definition of Done:** Timed DB restore succeeds well under 30 minutes (`RTO` recorded); KVKK doc + audit export verified.

#### Day 27 — Tue, Dec 29, 2026
- **Goal:** Execute Load & Latency Benchmark (`NFR-1` `≤ 1 s`, `NFR-2` `100` concurrent restaurants).
- **Related IDs:** `NFR-1`, `NFR-2`
- **Tasks:**
  - `@ismetcansezgin`: Author and run `k6` (or `Locust`) benchmark script (`tests/load/load_test.js`) simulating **100 concurrent restaurant tenants** submitting Waiter & QR orders while measuring end-to-end **Order POST → KDS WebSocket delivery latency** (`p50`, `p95`, `p99`) and validating `p95 ≤ 1.0 s` (`NFR-1`, `NFR-2`).
  - `@aydin-eng`: Monitor `kubectl top pods` and HPA replica scale-out during the 100-tenant stress run; tune FastAPI worker count / DB pool size if bottlenecks appear.
  - `@Nizco07`: Profile PostgreSQL query plans (`EXPLAIN ANALYZE`) under 100-tenant load and verify Redis cache hit rates.
  - `@Metehan29`: Measure KDS browser rendering performance with 50+ active order cards on screen.
- **Definition of Done:** Benchmark report saved to `tests/load/benchmark-report.md` proving `p95 ≤ 1 s` latency and stable throughput across 100 concurrent tenants.

#### Day 28 — Wed, Dec 30, 2026
- **Goal:** Execute Security, Data Integrity, and Usability verification (`NFR-4`, `NFR-7`, `NFR-8`).
- **Related IDs:** `NFR-4`, `NFR-5`, `NFR-7`, `NFR-8`
- **Tasks:**
  - `@Nizco07`: Run security audit: verify Argon2id hashes in DB, TLS 1.3 cipher scan, JWT tampering rejection, and automated cross-tenant RLS penetration tests (`NFR-4`, `NFR-5`).
  - `@ismetcansezgin`: Run concurrency torture test: 20 parallel requests for the last 1 unit of an item (must succeed exactly **1 time**, return `400` 19 times) + 10 parallel retries with same `Idempotency-Key` (must create **1 order**) (`NFR-8`).
  - `@Metehan29` & `@aydin-eng`: Conduct 5-person usability test (`NFR-7`) with team/peers unfamiliar with the UI, timing how fast they complete their first Waiter table order (target `≥ 90%` under 2 minutes) and logging any UX friction.
- **Definition of Done:** Zero overselling in concurrency test, zero duplicate orders, zero cross-tenant leaks, and usability target `≥ 90% < 2 min` recorded.

#### Day 29 — Thu, Dec 31, 2026 — Milestone 4 Gate (Feature Freeze)
- **Goal:** Fix all P0/P1 issues discovered in load, chaos, security, and usability tests; enforce strict **Feature Freeze**.
- **Related IDs:** All `US-1..5`, `FR-1..9`, `NFR-1..13`
- **Tasks:**
  - All 4 members: Triage and patch every critical/high bug from Days 25–28; re-run affected tests after fixes.
  - `@aydin-eng`: Merge `dev` → `main` once CI + K8s + load/security checks are green; lock feature scope.
- **Definition of Done (M4 Gate):** **Feature Freeze** enacted on `main`; only bug fixes, E2E test stabilization, documentation, and demo prep allowed from Jan 1 onward.

---

### Phase 5: Buffer, E2E Polish, Docs & Final Delivery (Jan 1 – Jan 5)

#### Day 30 — Fri, Jan 1, 2027 — New Year Buffer Day
- **Goal:** Absorb any residual spillover from Phase 4 and ensure rested team before final sprint.
- **Related IDs:** Buffer / Catch-up
- **Tasks:**
  - All 4 members: Optional light catch-up on any minor open P2 bug or visual polish; **no new features or architectural refactors**.
- **Definition of Done:** `main` remains clean and green with zero regressions.

#### Day 31 — Sat, Jan 2, 2027
- **Goal:** Complete automated Playwright E2E regression suite and cross-browser mobile polish (`NFR-12`).
- **Related IDs:** `US-1..5`, `FR-1..9`, `NFR-12`
- **Tasks:**
  - `@Metehan29`: Finalize Playwright E2E test suite (`tests/e2e/`) covering Waiter order entry, Customer QR ordering, KDS Mark Ready, Cashier Close Bill (+ Alt Flow A warning), and Manager Menu/Stock/Revenue report across desktop & mobile viewports.
  - `@ismetcansezgin`: Wire Playwright E2E smoke run into CI or automated verification script.
  - `@Nizco07` & `@aydin-eng`: Run full `pytest` + `Playwright` suite end-to-end against fresh seeded Docker Compose stack and verify zero console/network errors.
- **Definition of Done:** All Playwright E2E specs and `pytest` integration tests pass consecutively on a clean database.

#### Day 32 — Sun, Jan 3, 2027
- **Goal:** Synchronize all repository documentation (`README.md`, `RESPONSIBILITIES.md`, traceability, setup guide).
- **Related IDs:** Documentation & Traceability
- **Tasks:**
  - `@ismetcansezgin`: Update `README.md` with exact quickstart (`docker compose up`), Kubernetes deployment steps, system architecture diagram, and verified NFR test results (actual measured latency & throughput).
  - `@Nizco07`: Verify Requirements → Implementation → Test Traceability table is 100% accurate and complete.
  - `@aydin-eng`: Update `RESPONSIBILITIES.md` to reflect actual implemented code deliverables and PR contributions across all 4 members.
  - `@Metehan29`: Capture crisp screenshots of all 5 UI portals (Waiter, KDS, Customer QR, Cashier, Manager) for `README.md` and final slides.
- **Definition of Done:** Documentation cleanly reflects the live codebase with zero broken links or stale claims.

#### Day 33 — Mon, Jan 4, 2027
- **Goal:** Record backup live demo video and complete full team presentation & Q&A rehearsal.
- **Related IDs:** Final Presentation Readiness
- **Tasks:**
  - `@aydin-eng`: Record & edit a 2-minute live end-to-end demo video (real smartphone QR scan → `< 1 s` KDS chime → Mark Ready → Cashier checkout → Manager revenue chart → `kubectl get pods` / HPA output) as backup against live-demo network issues.
  - All 4 members: Run 2 timed presentation rehearsals covering requirements traceability, architecture decisions (atomic stock reservation + async worker, RLS multi-tenancy, WebSocket scaling), live demo flow, and anticipated instructor Q&A.
- **Definition of Done:** Backup demo video stored/linked and full presentation timed cleanly within class slot.

#### Day 34 — Tue, Jan 5, 2027 — Final Delivery & Presentation Day
- **Goal:** Clean-machine verification, release tag `v1.0.0`, and final project presentation/submission.
- **Related IDs:** All `US-1..5`, `FR-1..9`, `NFR-1..13`
- **Tasks:**
  - `@ismetcansezgin` & `@aydin-eng`: Perform clean-directory `git clone` + `docker compose up --build` + seed + smoke test; create annotated Git tag `v1.0.0` and push to `origin`.
  - `@Nizco07` & `@Metehan29`: Double-check GitHub repository cleanliness, CI badge green status, and live demo environment tabs/seed data before class.
  - All 4 members: Deliver final project presentation & live demonstration!
- **Definition of Done:** `v1.0.0` tagged and green on GitHub; live demo and final presentation successfully delivered.

---

## 6. Requirements Verification Matrix

| ID | Requirement | Implementing Component(s) | Verification Method / Artifact |
| :--- | :--- | :--- | :--- |
| **FR-1** | Waiter Tablet Order Entry | `order-service`, `frontend` (`/waiter`) | Integration test + Playwright Waiter E2E |
| **FR-2** | Invoice / Check Generation | `billing-reports-service`, `frontend` (`/cashier`) | Scenario 2 integration test + Playwright Cashier E2E |
| **FR-3** | KDS Order Tracking & Ready | `order-service`, `realtime-gateway`, `frontend` (`/kds`) | WebSocket FIFO test + Playwright KDS E2E |
| **FR-4** | Customer Ordering via QR Code | `order-service`, `menu-stock-service`, `frontend` (`/qr/:token`) | Scenario 1 integration test + mobile browser E2E |
| **FR-5** | Color-Coded Table Status | `order-service`, `realtime-gateway`, `frontend` (`/waiter`) | Multi-client WebSocket state sync test |
| **FR-6** | Stock Check & Deduction | `order-service` (atomic reserve), `stock-worker`, `menu-stock-service` | Sold-out block test + concurrent last-item race test |
| **FR-7** | Menu & Table Plan Management | `menu-stock-service`, `frontend` (`/manager`) | Manager CRUD API test + Playwright E2E |
| **FR-8** | Authentication & Role Management | `auth-service`, `services/shared/` RBAC, `frontend` guards | Role matrix auth test (4 roles + failed logins) |
| **FR-9** | Revenue Report | `billing-reports-service`, `frontend` (`/manager`) | Date-range SQL aggregation accuracy test |
| **NFR-1** | Order → KDS Latency `≤ 1 s` | `order-service`, Redis Pub/Sub, `realtime-gateway` | `k6`/`Locust` WebSocket latency benchmark (`p95 ≤ 1.0 s`) |
| **NFR-2** | Auto-scale `100` Restaurants | `k8s/` HPA, stateless FastAPI pods, Redis | 100-tenant concurrent load test + HPA scale verification |
| **NFR-3** | `99.9%` Availability | K8s multi-replica Deployments, `/healthz`, `/readyz`, PDB | Probes + rolling update + uptime check |
| **NFR-4** | Tenant Isolation & Password Hash | PostgreSQL RLS (`app.tenant_id`), `argon2-cffi` (Argon2id) | Cross-tenant RLS penetration suite + DB hash audit |
| **NFR-5** | Transport Encryption (`TLS 1.3`) | `infra/nginx/`, `k8s/` Ingress TLS 1.3 (`HTTPS` + `WSS`) | `openssl s_client -tls1_3` verification |
| **NFR-6** | Failover `≤ 60 s`, No Lost Orders | K8s replicas, DB transactions, Redis queue, graceful shutdown | Pod-kill chaos test measuring recovery `≤ 60 s` |
| **NFR-7** | Usability (`≥ 90%` `< 2 min`) | `frontend/` Waiter Tablet UX | 5-user timed usability trial |
| **NFR-8** | Data Integrity & No Duplicates | FK constraints, `idempotency_keys`, atomic stock update | Double-tap retry + parallel race integration tests |
| **NFR-9** | Backup & Recovery (`RTO ≤ 30 min`) | `scripts/backup_pg.sh`, `restore_pg.sh`, K8s `CronJob` | Timed PostgreSQL backup & restore drill |
| **NFR-10** | KVKK Compliance | `auth-service`, `docs/kvkk-compliance.md` | Data minimization + anonymization/deletion audit |
| **NFR-11** | Auditability (12-Month Retention) | `services/shared/` audit logger, `audit_logs` table | Audit event assertions (`ORDER_*`, `BILL_CLOSED`) + export |
| **NFR-12** | Mobile/Tablet Browser Portability | Responsive Tailwind React web app | iOS Safari / Android Chrome viewport & Playwright checks |
| **NFR-13** | Zero-Downtime Rolling Updates | K8s `RollingUpdate` (`maxUnavailable: 0`) + `/readyz` | Live `kubectl set image` under continuous polling (`0` errors) |

---

## 7. Critical Technical Decisions & Risk Mitigations

1. **Preventing Stock Overselling Race Conditions (`FR-6` / `NFR-8`):**
   - Checking stock with a plain `SELECT` and deducting asynchronously in `stock-worker` can oversell the last unit if two tables order simultaneously.
   - **Mitigation:** `order-service` executes an atomic conditional update inside the order PostgreSQL transaction (`UPDATE menu_items SET stock_qty = stock_qty - :qty WHERE id = :id AND tenant_id = :tid AND stock_qty >= :qty`) before returning `201 Created`, then enqueues `queue:stock_deduction` for `stock-worker` to write stock-movement ledger logs, refresh Redis cache, and emit `stock_updated` alerts.
2. **Password Hashing (`NFR-4`):**
   - Although early slides mentioned salted SHA-256, [Restaurant_SaaS_Requirements_Analysis.pdf](./presentations/Restaurant_SaaS_Requirements_Analysis.pdf) / project requirements also endorse **Argon2**. Implementation standardizes on **Argon2id** (`argon2-cffi`) as the memory-hard best practice.
3. **Order Cancellation Lifecycle (`NFR-11`):**
   - `NFR-11` requires logging order cancellations with timestamp and `user_id`. `order-service` therefore includes `PATCH /api/v1/orders/{id}/cancel` (permitted for Waiter/Manager prior to `Delivered`), restoring reserved stock and persisting `ORDER_CANCELLED` in `audit_logs`.
4. **Hard Feature Freeze on Day 29 (Dec 31):**
   - No new features after **December 31, 2026**, preserving **January 1–5** exclusively for buffer, Playwright regression, documentation alignment, demo recording, and clean-machine validation.
