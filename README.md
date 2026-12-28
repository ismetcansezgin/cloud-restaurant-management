# Cloud-Based Restaurant Order & Kitchen Management System

> **Software Engineering Course Project**  
> A multi-tenant, cloud-native (SaaS) real-time restaurant ordering and Kitchen Display System (KDS) supporting waiter tablet order entry, customer QR self-ordering, live kitchen tracking, cashier billing, and manager analytics.

---

## System Architecture

```mermaid
flowchart LR
    subgraph Clients["Browser & Mobile Clients (NFR-12)"]
        W["Waiter Tablet (/waiter)"]
        K["Chef KDS (/kds)"]
        C["Cashier (/cashier)"]
        M["Manager (/manager)"]
        Q["Customer QR (/qr/:token)"]
    end

    NX["Nginx Reverse Proxy & SPA\nTLS 1.3 (HTTPS + WSS)"]

    subgraph Services["FastAPI Microservices (non-root UID 10001)"]
        AUTH["auth-service\n(JWT + Argon2id + KVKK)"]
        MENU["menu-stock-service\n(Menu, Tables, QR, Audit)"]
        ORD["order-service\n(Idempotency + Atomic Stock)"]
        BILL["billing-reports-service\n(Checks + Revenue Reports)"]
        WS["realtime-gateway\n(WSS Tenant Rooms)"]
        WRK["stock-worker\n(Async Queue + DLQ)"]
    end

    PG["PostgreSQL 16\n(FORCE Row-Level Security)"]
    RD["Redis 7\n(Pub/Sub, Queue, Cache, JTI)"]

    W & K & C & M & Q --> NX
    NX --> AUTH & MENU & ORD & BILL & WS
    AUTH & MENU & ORD & BILL & WRK --> PG
    AUTH & MENU & ORD & BILL & WS & WRK --> RD
```

---

## Quickstart (Docker Compose)

### 1. Start the Full Stack

```bash
docker compose up -d --build
```

> **Windows Note:** If a native local PostgreSQL service already listens on port `5432`, run with an alternate host port:
> ```powershell
> $env:POSTGRES_PORT="5433"; docker compose up -d --build
> ```

### 2. Run Migrations & Seed Demo Data

```bash
alembic upgrade head
python scripts/seed.py
```

### 3. Open the App & Demo Accounts

Open **`https://localhost`** (accept the local self-signed TLS 1.3 certificate):

- **Tenant 1 (`bistro-istanbul`):** `waiter@bistro.local`, `chef@bistro.local`, `cashier@bistro.local`, `manager@bistro.local`
- **Tenant 2 (`aegean-kitchen`):** `waiter@aegean.local`, `chef@aegean.local`, `cashier@aegean.local`, `manager@aegean.local`
- **Default Password:** `DemoPass123!`

Portal routes: `/login`, `/waiter`, `/kds`, `/cashier`, `/manager`, and unauthenticated public `/qr/<token>`.

### 4. Multi-Device Testing (Same Wi-Fi or Remote)

- **Same Wi-Fi (LAN):** Set `LAN_IP=<your-local-ip>` before starting Compose so QR codes resolve to your LAN host (`docs/mobile-lan-qr-guide.md`).
- **Remote Teammates (Quick Tunnel):** `cloudflared tunnel --url https://localhost:443 --no-tls-verify`.

---

## Kubernetes Deployment & Verification (Kind)

Full local Kubernetes manifests live under `k8s/base/` (12 base resources + backup CronJobs) and `k8s/overlays/local/` (TLS 1.3 Ingress, HPAs `2..10` @ `70%` CPU, PDBs `minAvailable: 1`, `RollingUpdate maxUnavailable: 0`).

```bash
bash scripts/k8s_bootstrap_kind.sh
python scripts/verify_k8s_rolling_update.py --base-url https://localhost --target-image restaurant-menu-stock-service:rolling-v2
python scripts/verify_k8s_chaos_failover.py --base-url https://localhost --namespace restaurant-saas --max-recovery-seconds 60
python scripts/verify_ingress_tls13.py --base-url https://localhost
```

---

## Requirements Traceability & Verification Matrix

| ID | Requirement | Implementing Component(s) | Verification Artifact / Measured CI Result |
| :--- | :--- | :--- | :--- |
| **FR-1** | Waiter Tablet Order Entry | `order-service`, `frontend` (`/waiter`) | `tests/e2e/specs/portals-regression.spec.ts`, `test_day15_16_*` — **PASS** |
| **FR-2** | Invoice / Check Generation | `billing-reports-service`, `frontend` (`/cashier`) | `test_scenario2_billing_and_revenue_day12.py`, Alt Flow A E2E — **PASS** |
| **FR-3** | KDS Order Tracking & Ready | `order-service`, `realtime-gateway`, `frontend` (`/kds`) | `test_day17_kds_*`, `portals-regression.spec.ts` — **PASS** |
| **FR-4** | Customer Ordering via QR Code | `order-service`, `menu-stock-service`, `frontend` (`/qr/:token`) | `test_day18_scenario1_qr_mobile_e2e_live.py`, `portals-regression.spec.ts` — **PASS** |
| **FR-5** | Color-Coded Table Status | `order-service`, `realtime-gateway`, `frontend` (`/waiter`) | `test_tables_state_and_qr_links_day15.py`, WSS sync tests — **PASS** |
| **FR-6** | Stock Check & Deduction | `order-service` (atomic reserve), `stock-worker`, `menu-stock-service` | `test_order_day08_atomic_stock_db.py`, `test_stock_worker_day10.py` — **PASS** |
| **FR-7** | Menu & Table Plan Management | `menu-stock-service`, `frontend` (`/manager`) | `test_manager_price_stock_propagation_day20.py`, `test_day20_manager_dashboard.mjs` — **PASS** |
| **FR-8** | Authentication & Role Management | `auth-service`, `services/shared/`, `frontend` guards | `test_auth_login.py`, `test_auth_fr8_and_jwt_handling_day14.py` — **PASS** |
| **FR-9** | Revenue Report | `billing-reports-service`, `frontend` (`/manager`) | `test_manager_revenue_reconciliation_day20_live.py` — **PASS** |
| **NFR-1** | Order → KDS Latency `≤ 1 s` | `order-service`, Redis Pub/Sub, `realtime-gateway` | `scripts/run_load_benchmark.py`, `tests/load/load_test.js` (`p95 <= 1000 ms`) — **PASS** |
| **NFR-2** | Auto-scale `100` Restaurants | `k8s/` HPA (`2..10` CPU `70%`), stateless FastAPI, Redis | 100-tenant live benchmark (`100/100` delivered, `0` errors) — **PASS** |
| **NFR-3** | `99.9%` Availability | K8s multi-replica Deployments, `/healthz`, `/readyz`, PDBs | Kind CI + `test_day22_*_probes_live.py` — **PASS** |
| **NFR-4** | Tenant Isolation & Password Hash | PostgreSQL `FORCE RLS`, `argon2-cffi` (Argon2id) | `test_day27_28_load_concurrency_security_live.py` (`$argon2id$`, `0` RLS leaks) — **PASS** |
| **NFR-5** | Transport Encryption (`TLS 1.3`) | `infra/nginx/`, `k8s/` Ingress TLS 1.3 | `scripts/verify_ingress_tls13.py`, `scripts/verify_nginx_routing.py` — **PASS** |
| **NFR-6** | Failover `≤ 60 s`, No Lost Orders | K8s replicas, graceful shutdown, DB transactions | Kind Chaos CI: `25/25` confirmed, `0` lost, WSS reconnect `0.01 s`, `new_order` `0.1 ms` — **PASS** |
| **NFR-7** | Usability (`≥ 90%` `< 2 min`) | `frontend/` Waiter Tablet UX | Worksheet ready in [`tests/load/benchmark-report.md`](./tests/load/benchmark-report.md) (5-user live trial) |
| **NFR-8** | Data Integrity & No Duplicates | FKs, advisory-locked `idempotency_keys`, atomic stock SQL | `20×` last-1-stock (`1× 201`, `19× 400`), `10×` retry storm (`1` order) — **PASS** |
| **NFR-9** | Backup & Recovery (`RTO ≤ 30 min`) | `scripts/backup_pg.sh`, `restore_pg.sh`, K8s `CronJob`s | `test_day26_pg_backup_restore_drill_live.py`, `scripts/verify_restored_db_integrity.py` — **PASS** |
| **NFR-10** | KVKK Compliance | `auth-service` (`DELETE /api/v1/auth/users/{id}`) | [`docs/kvkk-compliance.md`](./docs/kvkk-compliance.md), `test_day26_kvkk_*` — **PASS** |
| **NFR-11** | Auditability (12-Month Retention) | `services/shared/audit.py`, `audit_logs`, `/manager` UI | `GET /api/v1/audit-logs` JSON/CSV, `test_day26_manager_audit_ui.mjs` — **PASS** |
| **NFR-12** | Mobile/Tablet Portability | Responsive React + Tailwind SPA | `scripts/verify_viewport_css.py`, Playwright 4-device config — **PASS** |
| **NFR-13** | Zero-Downtime Rolling Updates | K8s `RollingUpdate` (`maxUnavailable: 0`) + `preStop` | Kind CI: `903/903` HTTP `200`, `0` failed (`30.93 s`, `p95=11.86 ms`) — **PASS** |

---

## Documentation & Reports

- [`RESPONSIBILITIES.md`](./RESPONSIBILITIES.md) — Team roles & delivered engineering contributions
- [`docs/IMPLEMENTATION_PLAN.md`](./docs/IMPLEMENTATION_PLAN.md) — Full 34-day implementation schedule
- [`docs/api-contract.md`](./docs/api-contract.md) — Frozen cross-service REST & WebSocket contract
- [`docs/kvkk-compliance.md`](./docs/kvkk-compliance.md) — KVKK data minimization, anonymization & 12-month audit policy
- [`docs/backup-recovery-drill.md`](./docs/backup-recovery-drill.md) — PostgreSQL backup CronJobs & RTO drill runbook
- [`docs/mobile-lan-qr-guide.md`](./docs/mobile-lan-qr-guide.md) — Real smartphone QR testing over LAN
- [`tests/load/k8s-verification.md`](./tests/load/k8s-verification.md) — Kind rolling update, chaos failover & TLS 1.3 evidence
- [`tests/load/benchmark-report.md`](./tests/load/benchmark-report.md) — Load, concurrency, security & `NFR-7` usability report

---

## Repository Structure

```text
.
├── alembic/                  # PostgreSQL 16 migrations + FORCE RLS policies
├── docs/                     # Contracts, runbooks, KVKK policy & presentations
├── frontend/                 # React 18 + TypeScript + Tailwind SPA (5 portals)
├── infra/                    # Dockerfiles, Nginx TLS 1.3 proxy, Postgres init
├── k8s/                      # Base manifests, local TLS 1.3 overlay, Kind config
├── scripts/                  # Seed, backup/restore, K8s & load benchmark verifiers
├── services/                 # 6 backend services + services/shared/
│   ├── auth-service/
│   ├── billing-reports-service/
│   ├── menu-stock-service/
│   ├── order-service/
│   ├── realtime-gateway/
│   └── stock-worker/
└── tests/                    # Unit, live integration, Playwright E2E, k6 load
```

## Group Members

For full task and deliverable breakdowns, see [`RESPONSIBILITIES.md`](./RESPONSIBILITIES.md).

| Member | GitHub | Primary Focus |
| :--- | :--- | :--- |
| **Aydın Güler** | `@aydin-eng` | Infrastructure, Docker/Nginx, Kubernetes, Backup CronJobs, Demo Video |
| **İsmet Can Sezgin** | `@ismetcansezgin` | `order-service`, `realtime-gateway`, `stock-worker`, NFRs, Chaos & Load Verification |
| **Metehan Karagül** | `@Metehan29` | React/Tailwind Frontend (all 5 portals), Playwright E2E Suite, User Stories |
| **Engin Deniz Yazar** | `@Nizco07` | `auth-service`, `menu-stock-service`, `billing-reports-service`, RLS/KVKK/Security |
