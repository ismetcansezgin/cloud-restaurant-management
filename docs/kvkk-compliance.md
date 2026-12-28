# KVKK Compliance & 12-Month Audit Log Policy (Day 26 — NFR-10, NFR-11)

This document records how the Cloud-Based Multi-Tenant Restaurant Order & Kitchen Management System complies with **Turkish Law No. 6698 on the Protection of Personal Data (KVKK)** (`NFR-10`) and the **12-month operational/security auditability mandate** (`NFR-11`).

---

## 1. Data Minimization (`NFR-10`, KVKK Art. 4)

The system collects strictly the minimum data required for restaurant operations:

| Subject | Endpoints | Stored Fields | Personal Data Collected |
| :--- | :--- | :--- | :--- |
| **Dining Customers (QR Self-Ordering)** | `GET /api/v1/qr/{token}/menu`, `POST /api/v1/qr/{token}/orders`, `GET /api/v1/qr/{token}/orders/{order_id}` | `tenant_id`, `table_id`, `source='qr'`, ordered items, notes, totals | **None.** No customer name, phone number, email, national ID, or payment card data is collected or stored. |
| **Staff Accounts** | `POST /api/v1/auth/login`, `GET /api/v1/auth/users`, `POST /api/v1/auth/users` | `tenant_id`, `full_name`, `email`, `role`, `is_active`, Argon2id `password_hash` | Strictly operational work identity (`full_name`, `email`, `role`). Passwords are never stored in plaintext (Argon2id via `argon2-cffi`). |
| **Billing & Financial Records** | `POST /api/v1/bills/close`, `GET /api/v1/reports/revenue` | `table_id`, `cashier_user_id`, `payment_method` (`cash` / `card`), `subtotal`, `tax_amount`, `grand_total`, `closed_at` | Internal staff actor UUID only; zero card PANs or external customer identities. |
| **Audit Trail** | `GET /api/v1/audit-logs` | `tenant_id`, `user_id` (nullable), `action`, `entity_type`, `entity_id`, `metadata` (JSONB), `created_at` | Actor UUID and non-sensitive operational context; plaintext secrets/passwords/tokens are never logged. |

---

## 2. Right to Erasure / Staff Anonymization (`NFR-10`, KVKK Art. 7 & Art. 11)

Because restaurant financial records (`bills`, `orders`, `stock_ledger`, and `audit_logs`) carry mandatory accounting and audit foreign keys, staff erasure is implemented as **irreversible pseudonymization/anonymization** rather than destructive cascading deletion:

- **Endpoint:** `DELETE /api/v1/auth/users/{user_id}` (`services/auth-service/app/router.py`, **Manager-only** RBAC)
- **Self-Protection:** Rejects self-anonymization by the currently signed-in Manager with `400 Bad Request`.
- **Tenant Isolation:** Enforces both explicit `User.tenant_id == current_user.tenant_id` filtering and PostgreSQL `FORCE ROW LEVEL SECURITY`.
- **Anonymization Mutations:**
  - `is_active = false` (immediately blocks future logins and token refreshes)
  - `full_name = "Deleted User"`
  - `email = "anonymized-<uuid>@redacted.local"`
  - `password_hash = "!ANONYMIZED"` (unusable hash sentinel; cannot match any Argon2id verification)
  - `updated_at = <UTC now>`
- **Audit Record:** Writes an immutable `USER_ANONYMIZED` entry into `audit_logs` referencing the anonymized `entity_id` and acting Manager `user_id`.
- **Referential Integrity:** Historical `orders`, `bills`, `stock_ledger`, and `audit_logs` rows remain structurally intact with zero orphaned foreign keys.

---

## 3. 12-Month Audit Log Retention & Export (`NFR-11`)

- **Storage Model:** Append-only `audit_logs` table (`services/shared/models.py`, written exclusively via `write_audit_log()` in `services/shared/audit.py` inside the active tenant RLS transaction).
- **Mandatory Retention Policy:** Minimum **12 months (365 days)** online queryable retention per tenant. Application role (`restaurant_app`) queries are strictly isolated by PostgreSQL `FORCE ROW LEVEL SECURITY`.
- **Indexing for 12-Month Queries:**
  - `ix_audit_logs_tenant_created_at` on `(tenant_id, created_at)`
  - `ix_audit_logs_tenant_action_created` on `(tenant_id, action, created_at)`
- **Canonical Audited Actions (`AuditAction` enum):**
  - Authentication & Staff: `LOGIN_SUCCEEDED`, `LOGIN_FAILED`, `USER_CREATED`, `USER_ANONYMIZED`
  - Menu & QR Security: `STOCK_UPDATED`, `QR_TOKEN_ROTATED`
  - Orders & Billing: `ORDER_CREATED`, `ORDER_READY`, `ORDER_DELIVERED`, `ORDER_CANCELLED`, `BILL_CLOSED`
  - Unknown-tenant login failures are written to structured stdout JSON logs (`log_unknown_tenant_login_failed`) without creating cross-tenant database rows.
- **Manager Query & Export API:**
  - `GET /api/v1/audit-logs?action=<ACTION>&from=<ISO8601>&to=<ISO8601>&limit=<1..1000>&offset=<>=0>&format=json|csv`
  - Enforces **Manager-only** RBAC (`require_manager`) and sets `Cache-Control: no-store`.
  - Streams RFC 4180 CSV (`text/csv; charset=utf-8`, `Content-Disposition: attachment; filename="audit-logs.csv"`) with columns:
    `id,tenant_id,user_id,action,entity_type,entity_id,metadata,created_at`.
- **Manager UI:** Available under `/manager` → **Revenue & Audit** tab with action dropdown filtering, text search (entity, actor, metadata), 12-month retention indicator, and one-click CSV export.

---

## 4. Backup Retention & Related Security Controls

| Control | Requirement | Implementation & Reference |
| :--- | :--- | :--- |
| **Multi-Tenant Isolation** | `NFR-4` | PostgreSQL `FORCE ROW LEVEL SECURITY` scoped by transaction-local `app.tenant_id` (`services/shared/db.py`, Alembic migrations) |
| **Password Hashing** | `NFR-4` | Argon2id (`argon2-cffi`) via `services/shared/security.py` |
| **Transport Encryption** | `NFR-5` | TLS 1.3 enforced on Nginx and Kubernetes Ingress for all `HTTPS` and `WSS` traffic |
| **Backup Retention & RTO** | `NFR-9` | Hourly WAL/incremental snapshots retained **72 hours**; daily full compressed `pg_dump` retained **30 days** (`k8s/base/postgres-backup-cronjobs.yaml`); verified `RTO <= 30 min` (`docs/backup-recovery-drill.md`) |

> **Operational Note on Backup Expiration:** When a staff member is anonymized under KVKK, live database tables reflect the redacted values immediately. Encrypted/isolated backup archives age out automatically per the backup retention schedule (`72h` incremental / `30d` full), and any future restore must preserve the current anonymization state if restored within the retention window.

---

## 5. Verification Artifacts

- **Unit Tests:** `tests/unit/test_day26_kvkk_and_restored_integrity.py` (compliance contract, 12-month query range, CSV schema parity, and restored-DB integrity evaluator).
- **Frontend Tests:** `tests/e2e/test_day26_manager_audit_ui.mjs` (Manager Audit Log filtering, CSV export formatting, and UI control contracts).
- **Live Integration Tests:** `tests/integration/test_day26_kvkk_audit_and_restored_integrity_live.py` (live staff creation → login → `DELETE /api/v1/auth/users/{user_id}` anonymization → login `401` → 365-day audit JSON/CSV export + cross-tenant isolation → live backup/restore referential integrity check across `orders`, `order_items`, `bills`, `stock_ledger`, `audit_logs`, and `idempotency_keys`).
- **Backup & Restore Drill:** `tests/integration/test_day26_pg_backup_restore_drill_live.py` and `scripts/verify_restored_db_integrity.py`.
