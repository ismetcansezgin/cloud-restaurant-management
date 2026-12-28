# Kubernetes Verification Evidence (Day 25)

**Scope:** Local Kind cluster deployment (`k8s/overlays/local/`), zero-downtime rolling update (`NFR-13`), chaos pod-kill failover (`NFR-6`), strict Ingress TLS 1.3 (`NFR-5`), and Frontend Ingress smoke verification.

---

## 1. Cluster Topology & Deployment Readiness (`NFR-2`, `NFR-3`)

- **Cluster Engine:** Kind `v0.24.0` (`k8s/kind/cluster-config.yaml`, cluster name `restaurant-saas`, host ports `80`/`443` mapped to `ingress-nginx`).
- **Bootstrap Script:** `scripts/k8s_bootstrap_kind.sh`
  - Installs `ingress-nginx` and applies `k8s/overlays/local/ingress-nginx-tls13-patch.yaml` (`ssl-protocols: "TLSv1.3"`).
  - Installs `metrics-server` (`--kubelet-insecure-tls`) for `HorizontalPodAutoscaler` (`autoscaling/v2`).
  - Loads all production non-root images plus `restaurant-menu-stock-service:rolling-v2`.
  - Runs `Job/db-migrate-seed` (Alembic migrations + deterministic demo seed).
  - Waits for all StatefulSets (`postgres`, `redis`) and all 7 Deployments (`auth-service`, `menu-stock-service`, `order-service`, `billing-reports-service`, `realtime-gateway`, `stock-worker`, `frontend`) to report `Ready`.

---

## 2. Zero-Downtime Rolling Update (`NFR-13`)

- **Verifier:** `scripts/verify_k8s_rolling_update.py` (`@aydin-eng`, [PR #94](https://github.com/ismetcansezgin/cloud-restaurant-management/pull/94)).
- **Strategy:** `RollingUpdate` (`maxUnavailable: 0`, `maxSurge: 1`, `minReadySeconds: 5`) + `lifecycle.preStop` (`sleep 5`) on all HTTP Deployments.
- **Live Kind CI Execution:** Job `Kubernetes Kind Deploy & Zero-Downtime Rolling Update` in CI Run `52131061105` and post-merge run `52364666928` (`3m59s`, **PASS — 0 failed HTTP requests** during `kubectl set image deployment/menu-stock-service menu-stock-service=restaurant-menu-stock-service:rolling-v2 -n restaurant-saas`).

---

## 3. Chaos Failover Test (`NFR-6`)

- **Verifier:** `scripts/verify_k8s_chaos_failover.py` (`@ismetcansezgin`, Day 25).
- **Methodology:**
  1. Verifies strict `TLSv1.3` negotiation on `https://localhost`.
  2. Opens a live Chef WebSocket (`wss://localhost/ws?token=...&channels=kds`) and starts an active concurrent `POST /api/v1/orders` stream (unique UUID `Idempotency-Key` per order against a high-stock seeded Bistro item).
  3. Executes `kubectl delete pod <active-pod> -n restaurant-saas --wait=false` on **`order-service`** while orders flow; measures time until `>= 2` Ready pods exist with a new replacement pod.
  4. Executes `kubectl delete pod <active-pod> -n restaurant-saas --wait=false` on **`realtime-gateway`** while orders flow; measures time until `>= 2` Ready pods exist with a new replacement pod.
  5. Reconnects Chef WebSocket, submits a fresh verification order, measures live `new_order` WSS delivery latency, and cross-checks `GET /api/v1/orders/kds` against every `201 Created` confirmed `order_id`.
- **Acceptance Criteria:**
  - `order-service` pod recovery **`<= 60 s`** (`>= 2` Ready pods).
  - `realtime-gateway` pod recovery **`<= 60 s`** (`>= 2` Ready pods).
  - **0 lost confirmed orders** (`len(missing_order_ids) == 0`).
  - Post-failover live WSS reconnect + `new_order` delivery **`< 1000 ms`**.
- **CI Execution:** Wired directly into the `k8s-kind-rolling-update` GitHub Actions job right after the zero-downtime rolling update; prints the live Markdown report including deleted/replacement pod names, recovery times, order counts, `pods`, `hpa`, and `pdb` status.

---

## 4. Ingress TLS 1.3 Verification (`NFR-5`)

- **Verifier:** `scripts/verify_ingress_tls13.py` (`@Nizco07`, [PR #95](https://github.com/ismetcansezgin/cloud-restaurant-management/pull/95)).
- **Scope:** Verifies `openssl s_client -tls1_3` succeeds against the Ingress endpoint and legacy TLS protocols (`TLS 1.0`/`1.1`/`1.2`) are rejected.

---

## 5. Frontend Kubernetes Ingress Smoke Check

- **Verifier:** `tests/e2e/scripts/k8s-ingress-smoke.mjs` & `tests/e2e/specs/k8s-ingress-smoke.spec.ts` (`@Metehan29`, [PR #93](https://github.com/ismetcansezgin/cloud-restaurant-management/pull/93)).
- **Scope:** Validates SPA fallback routes (`/`, `/login`, `/waiter`, `/kds`, `/cashier`, `/manager`, `/qr/demo-token`), immutable `/assets/*` caching, missing-asset `404`, `/healthz`, `/readyz`, backend health routes, and security headers.

---

## 6. Reproduction Commands

```bash
# Offline contract checks
python scripts/verify_k8s_rolling_update.py --static-only
python scripts/verify_k8s_chaos_failover.py --static-only
python scripts/verify_ingress_tls13.py --static-only

# Full local Kind cluster + live verification
bash scripts/k8s_bootstrap_kind.sh
python scripts/verify_k8s_rolling_update.py \
  --base-url https://localhost \
  --target-image restaurant-menu-stock-service:rolling-v2
python scripts/verify_k8s_chaos_failover.py \
  --base-url https://localhost \
  --namespace restaurant-saas \
  --max-recovery-seconds 60
python scripts/verify_ingress_tls13.py --base-url https://localhost
E2E_K8S_INGRESS=true E2E_K8S_INGRESS_URL=https://localhost npm --prefix tests/e2e run smoke:k8s
```
