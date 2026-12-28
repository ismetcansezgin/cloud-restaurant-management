# PostgreSQL Backup, Recovery & RTO Drill Runbook (Day 26 — NFR-9)

## 1. Recovery Objectives (`NFR-9`)

| Objective | Target | Implementation |
| :--- | :--- | :--- |
| **RPO (Recovery Point Objective)** | `≤ 1 hour` | `CronJob/postgres-backup-hourly` (`0 * * * *`) triggers `CHECKPOINT` + `pg_switch_wal()` + incremental custom-format `pg_dump` snapshot (retained `72h`) |
| **Daily Full Backup** | Daily `02:00 UTC` | `CronJob/postgres-backup-daily` (`0 2 * * *`) runs custom-format compressed `pg_dump` (`-Fc -Z 6`) + SHA-256 checksum + `.meta.json` (retained `30d`) |
| **RTO (Recovery Time Objective)** | `≤ 30 min (1800s)` | `scripts/restore_pg.sh` verifies SHA-256, restores via `pg_restore --exit-on-error`, restores `restaurant_app` grants, verifies table counts & `FORCE ROW LEVEL SECURITY`, and asserts `RTO ≤ 1800s` |
| **Durable Storage** | Kubernetes PVC | `PersistentVolumeClaim/postgres-backups` (`10Gi`, `ReadWriteOnce`, namespace `restaurant-saas`) |

---

## 2. Kubernetes CronJobs (`k8s/base/postgres-backup-cronjobs.yaml`)

Both CronJobs run as non-root `UID 70` (`postgres:16-alpine`), `readOnlyRootFilesystem: true`, `allowPrivilegeEscalation: false`, `capabilities.drop: [ALL]`, and `concurrencyPolicy: Forbid`:

- **`postgres-backup-hourly`** (`schedule: "0 * * * *"`) → `/scripts/backup_pg.sh --mode incremental --backup-dir /backups`
- **`postgres-backup-daily`** (`schedule: "0 2 * * *"`) → `/scripts/backup_pg.sh --mode full --backup-dir /backups`

Trigger an on-demand backup Job in Kubernetes:

```bash
kubectl create job --from=cronjob/postgres-backup-daily manual-backup-$(date +%s) -n restaurant-saas
```

---

## 3. Running a Timed Restore Drill Locally or in CI

### Against Local Docker Compose PostgreSQL

```bash
# 1. Create a verified full backup + SHA-256 + metadata
PGPASSWORD=change_me_admin_local_only \
  bash scripts/backup_pg.sh --mode full --backup-dir /tmp/pg-backups --container restaurant-postgres

# 2. Execute a timed restore drill into an isolated scratch DB (asserts RTO <= 1800s)
PGPASSWORD=change_me_admin_local_only \
  bash scripts/restore_pg.sh \
    --backup-dir /tmp/pg-backups \
    --target-db restaurant_saas_rto_drill \
    --create-target-db \
    --rto-limit-seconds 1800 \
    --container restaurant-postgres \
    --report-out /tmp/rto-drill-report.md
```

### Automated CI Verification

Every PR runs `tests/integration/test_day26_pg_backup_restore_drill_live.py` against live PostgreSQL 16 inside `Live Docker Compose Stack & Integration Smoke`, verifying:
1. Full and hourly incremental backups produce valid `pg_restore --list` archives, `.sha256`, and `.meta.json`.
2. Timed restore into an isolated scratch DB completes well under `1800s` (`NFR-9`) with exact row-count parity, preserved `FORCE ROW LEVEL SECURITY`, and zero orphaned foreign keys across `orders`, `order_items`, `bills`, and `idempotency_keys`.
3. Single-byte corruption is rejected immediately via SHA-256 verification before modifying the target database.
