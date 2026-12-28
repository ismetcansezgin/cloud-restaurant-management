# Load, Concurrency, Security & Usability Verification Report (Days 27–28)

This document consolidates the automated performance, concurrency, security, and usability verification suite covering **`NFR-1`**, **`NFR-2`**, **`NFR-4`**, **`NFR-5`**, **`NFR-7`**, and **`NFR-8`**.

---

## 1. Day 27 — 100-Tenant Load & KDS Latency Benchmark (`NFR-1`, `NFR-2`)

### Acceptance Targets
- **`NFR-1` (Real-Time Latency):** End-to-end `POST /api/v1/orders` → Chef KDS WebSocket `new_order` delivery **`p95 <= 1000 ms (1.0 s)`**.
- **`NFR-2` (Scalability):** Sustain **100 concurrent restaurant tenants** submitting live orders simultaneously with **0 failed orders** and **100% KDS delivery**.
- **Kubernetes Auto-Scaling (`k8s/overlays/local/`):** `HorizontalPodAutoscaler` (`autoscaling/v2`) configured for `order-service` and `realtime-gateway` (`minReplicas: 2`, `maxReplicas: 10`, target CPU `70%`).

### Reproduction Commands

**Option A — Python Live Benchmark Runner (runs automatically in CI):**
```bash
python scripts/run_load_benchmark.py \
  --base-url https://localhost \
  --admin-dsn postgresql://postgres:change_me_admin_local_only@127.0.0.1:5432/restaurant_saas \
  --tenants 100 \
  --concurrency 25 \
  --max-p95-ms 1000 \
  --report-out /tmp/benchmark-report.md
```

**Option B — `k6` Sustained Load Test (`tests/load/load_test.js`):**
```bash
BASE_URL=https://localhost LOAD_VUS=100 LOAD_DURATION=30s k6 run tests/load/load_test.js
```

### Hot-Path PostgreSQL Query Profiling (`EXPLAIN ANALYZE`)
`scripts/run_load_benchmark.py` profiles the two hottest tenant-scoped queries inside PostgreSQL 16 after the 100-tenant run:
1. `kds_queue_by_tenant_status` — backed by `ix_orders_tenant_status_created_at` on `(tenant_id, status, created_at)`.
2. `menu_by_tenant_category` — backed by `ix_menu_items_tenant_category` on `(tenant_id, category)` and `ix_menu_items_tenant_available`.

> Latest measured CI numbers (`p50`, `p95`, `p99`, throughput, and `EXPLAIN ANALYZE` execution times) are printed verbatim inside the `Live Docker Compose Stack & Integration Smoke` job log on every PR and synced into `README.md` during Day 32 docs sync.

---

## 2. Day 28 — Concurrency Torture Suite (`NFR-8`)

Executed live in `tests/integration/test_day27_28_load_concurrency_security_live.py`:

| Scenario | Concurrency | Expected Invariant |
| :--- | :--- | :--- |
| **Last-1-Unit Stock Race** | `20` parallel `POST /api/v1/orders` (20 distinct UUID `Idempotency-Key`s) for a menu item with `stock_qty = 1` | Exactly **`1 × 201 Created`**, **`19 × 400 Bad Request`**, final DB `stock_qty == 0` (**zero overselling**) |
| **Idempotency Retry Storm** | `10` parallel `POST /api/v1/orders` with the **exact same UUID `Idempotency-Key`** on an item with `stock_qty = 10` | **`0 × 5xx`**, all successful responses return the **same single `order_id`**, DB contains **`1` order row**, stock decreases by exactly **`1`** (`10 -> 9`) |

---

## 3. Day 28 — Security & Multi-Tenant Isolation Audit (`NFR-4`, `NFR-5`)

Executed live across `tests/integration/test_day27_28_load_concurrency_security_live.py` and `scripts/verify_ingress_tls13.py`:

1. **Password Hashing (`NFR-4`):** Verifies every active row in `users` uses memory-hard **Argon2id** (`$argon2id$...`).
2. **JWT Tampering & `alg=none` Rejection (`NFR-4`):** Verifies tampered signatures and unsigned `alg=none` JWTs are rejected with `401 Unauthorized` across `/api/v1/auth/me`, `/api/v1/orders/kds`, and `/api/v1/audit-logs`.
3. **PostgreSQL Row-Level Security (`NFR-4`):** Connects directly as `restaurant_app` (`NOSUPERUSER NOBYPASSRLS`) **without** setting `app.tenant_id` and asserts **`0` rows** are returned from `users`, `orders`, `bills`, and `audit_logs`.
4. **Cross-Tenant API Isolation (`NFR-4`):** Verifies Aegean Kitchen's Manager JWT cannot access Bistro Istanbul's table bill preview (`/api/v1/bills/table/{bistro_table_id}` returns `404`).
5. **Transport Encryption (`NFR-5`):** TLS 1.3 enforced on Nginx and Kubernetes Ingress (`HTTPS` + `WSS`), verified via `scripts/verify_ingress_tls13.py` and `scripts/verify_nginx_routing.py`.

---

## 4. Day 28 — Usability Trial Worksheet (`NFR-7`)

**Target:** `>= 90%` of first-time users complete their first Waiter table order (`/waiter`) in **under 2 minutes (`120 s`)** without assistance.

| Participant | Role Familiarity | First Table Order Time (s) | `< 120 s`? | UX Friction Notes |
| :--- | :--- | ---: | :--- | :--- |
| P1 (Teammate) | _TBD (live session)_ | _TBD_ | _TBD_ | _TBD_ |
| P2 (Teammate) | _TBD (live session)_ | _TBD_ | _TBD_ | _TBD_ |
| P3 (Teammate) | _TBD (live session)_ | _TBD_ | _TBD_ | _TBD_ |
| P4 (Teammate) | _TBD (live session)_ | _TBD_ | _TBD_ | _TBD_ |
| P5 (External Peer) | _TBD (live session)_ | _TBD_ | _TBD_ | _TBD_ |

> Complete this table during the 4-teammate + 1 peer live Docker Compose walkthrough before the final presentation and record the measured pass rate.

---

## 5. Related Verified Resilience Evidence (Day 25–26)

- **Zero-Downtime Rolling Update (`NFR-13`):** Kind CI `PASS` (`0` failed HTTP requests during `kubectl set image`).
- **Chaos Failover (`NFR-6`):** Kind CI `PASS` (`order-service` recovered in `10.72 s`, `realtime-gateway` in `10.85 s`, `25/25` confirmed orders preserved, `0` lost orders, WSS reconnect `0.01 s`).
- **Backup & Recovery (`NFR-9`):** Timed PostgreSQL restore drill + 10 referential-integrity checks `PASS` (`RTO << 30 min`).
