# Group Members & Responsibilities

**Project:** Cloud-Based Restaurant Order & Kitchen Management System  
**Course:** Software Engineering / Requirements Engineering

This document tracks both the initial **Requirements Engineering & Modeling** deliverables (Phase 0) and the **Full-Stack Implementation & Verification** deliverables (Phases 1–5) across all four team members.

---

## Summary Table

| Member | GitHub | Phase 0 (Requirements & Modeling) | Phases 1–5 (Implemented Engineering Deliverables) |
| :--- | :--- | :--- | :--- |
| **Aydın Güler** | `@aydin-eng` | Multi-tenant cloud architecture, 1-minute demo video, slide deck & repo setup | Monorepo & CI scaffolding, Nginx TLS 1.3 reverse proxy, non-root Dockerfiles (`UID 10001`), `k8s/base/` & `k8s/overlays/local/` (Ingress, HPA, PDB), Kind bootstrap & zero-downtime rolling update (`NFR-13`), PostgreSQL backup/restore CronJobs (`NFR-9`) |
| **İsmet Can Sezgin** | `@ismetcansezgin` | NFR 1–13, Traceability Matrix, Scenarios 1 & 2, interaction diagrams | `order-service` (advisory-locked `Idempotency-Key`, atomic stock reservation, KDS FIFO & cancellation), `realtime-gateway` (JWT + `revoked_jti`, RBAC channels, Redis Pub/Sub multi-replica), `stock-worker` (DLQ + heartbeat), Kind Chaos Failover (`NFR-6`), restored DB integrity verifier, 100-tenant load benchmark (`NFR-1`/`NFR-2`), concurrency torture (`NFR-8`), Playwright E2E & final docs sync |
| **Metehan Karagül** | `@Metehan29` | Problem/solution scope, stakeholders, US-1..5 & INVEST backlog | React 18 + TypeScript + Tailwind SPA across all 5 portals (`/waiter`, `/kds`, `/cashier`, `/manager`, `/qr/:token`), mobile responsive polish (`NFR-12`), KDS audio alerts, printable QR/check modals, isolated Playwright E2E workspace (`tests/e2e/`), fixtures & Ingress smoke checks |
| **Engin Deniz Yazar** | `@Nizco07` | FR-1..9, preconditions/postconditions, QR expansion & Use Case Diagram | `auth-service` (Argon2id, JWT rotation, Redis JTI revocation, KVKK anonymization), `menu-stock-service` (Menu/Table CRUD, rotatable signed QR tokens, `audit_logs` JSON/CSV), `billing-reports-service` (Scenario 2 billing + Alt Flow A, revenue SQL reports), PostgreSQL 16 `FORCE RLS` migrations, DB bootstrap Job & TLS 1.3 `openssl` verification |

---

## Detailed Engineering Contributions

### Aydın Güler (`@aydin-eng`)
- **CI/CD & Infrastructure:** GitHub Actions pipelines, `docker-compose.yml`, non-root slim multi-stage Dockerfiles, Nginx TLS 1.3 single-origin SPA proxy (`infra/nginx/`).
- **Kubernetes & Resilience:** `k8s/base/`, `k8s/overlays/local/` (TLS 1.3 Ingress, `HorizontalPodAutoscaler`, `PodDisruptionBudget`, `RollingUpdate`), `scripts/k8s_bootstrap_kind.sh`, `scripts/verify_k8s_rolling_update.py` (`903/903` HTTP `200`, `0` failed).
- **Disaster Recovery:** `scripts/backup_pg.sh`, `scripts/restore_pg.sh`, `k8s/base/postgres-backup-cronjobs.yaml`, `docs/backup-recovery-drill.md`.
- **Course Deliverables:** [Architecture & Demo PDF](./docs/presentations/Restaurant_SaaS_Architecture_and_Demo.pdf), [Requirements PPTX](./docs/presentations/Restaurant_SaaS_Requirements.pptx).

### İsmet Can Sezgin (`@ismetcansezgin`)
- **Order, Realtime & Worker Services:** `services/order-service/` (atomic conditional stock update, deadlock-safe sorting, advisory-locked `Idempotency-Key`), `services/realtime-gateway/` (tenant room fan-out, graceful `1001` drain), `services/stock-worker/` (exponential backoff, DLQ, atomic heartbeat).
- **Non-Functional Verification (`NFR-1..13`):** `scripts/verify_k8s_chaos_failover.py` (`25/25` confirmed, `0` lost orders), `scripts/verify_restored_db_integrity.py`, `scripts/run_load_benchmark.py`, `tests/load/load_test.js`, concurrency torture & security audit live tests, `docs/kvkk-compliance.md`.
- **Integration & Delivery:** Contract freeze in [`docs/api-contract.md`](./docs/api-contract.md), Manager Audit UI completion, Playwright 5-portal regression spec, and final [`README.md`](./README.md) & traceability sync.
- **Course Deliverables:** [Requirements Analysis PDF](./docs/presentations/Restaurant_SaaS_Requirements_Analysis.pdf), [`README.md`](./README.md), [`RESPONSIBILITIES.md`](./RESPONSIBILITIES.md).

### Metehan Karagül (`@Metehan29`)
- **Frontend Portals (`frontend/`):** Role-protected AppShell, live WebSocket store, Waiter floor plan & order drawer, KDS FIFO queue & Web Audio chime alerts, public mobile QR ordering view, Cashier billing & printable check modal, Manager menu/table/QR/revenue/audit tabs.
- **Production Build & E2E:** Vite chunk splitting & SPA fallback checks, responsive viewport verification (`NFR-12`), isolated Playwright workspace (`tests/e2e/`), role login/table fixtures, and K8s Ingress smoke tests.
- **Course Deliverables:** [Requirements Analysis PDF](./docs/presentations/Restaurant_SaaS_Requirements_Analysis.pdf), [Baseline Requirements PDF](./docs/presentations/Restaurant_SaaS_Requirements_NoQR.pdf).

### Engin Deniz Yazar (`@Nizco07`)
- **Auth, Menu, Billing & Data Layer:** `services/auth-service/` (Argon2id, login rate limiting, atomic refresh revocation, KVKK staff anonymization), `services/menu-stock-service/` (CRUD, signed rotatable QR tokens, audit log query/CSV export), `services/billing-reports-service/` (Scenario 2 checks, tax calculations, zero-filled daily revenue report).
- **Security & Database Operations:** Alembic migrations & PostgreSQL 16 `FORCE ROW LEVEL SECURITY` (`app.tenant_id`), `k8s/base/db-migrate-job.yaml`, `scripts/run_db_bootstrap.py`, `scripts/verify_ingress_tls13.py` (`openssl s_client -tls1_3`).
- **Course Deliverables:** [Requirements Analysis PDF](./docs/presentations/Restaurant_SaaS_Requirements_Analysis.pdf), [Architecture & Demo PDF](./docs/presentations/Restaurant_SaaS_Architecture_and_Demo.pdf).
