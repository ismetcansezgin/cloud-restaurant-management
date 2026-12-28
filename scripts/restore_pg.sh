#!/usr/bin/env bash
set -euo pipefail

# =============================================================================
# Day 26 Timed PostgreSQL Restore & RTO Verification Script (NFR-9: RTO <= 30m)
#
# Restores a custom-format PostgreSQL backup produced by `scripts/backup_pg.sh`,
# verifies SHA-256 integrity, optionally creates a clean target database, runs
# post-restore table & RLS verification queries, and enforces RTO <= 1800s.
# Never prints database credentials to stdout/stderr.
# =============================================================================

BACKUP_FILE=""
BACKUP_DIR="${BACKUP_DIR:-/tmp/pg-backups}"
TARGET_DB=""
CREATE_TARGET_DB="false"
VERIFY_CHECKSUM="true"
RTO_LIMIT_SECONDS="${RTO_LIMIT_SECONDS:-1800}"
PG_CONTAINER="${PG_CONTAINER:-}"
REPORT_OUT=""

while [ "$#" -gt 0 ]; do
    case "$1" in
        --backup-file)
            BACKUP_FILE="$2"
            shift 2
            ;;
        --backup-dir)
            BACKUP_DIR="$2"
            shift 2
            ;;
        --target-db)
            TARGET_DB="$2"
            shift 2
            ;;
        --create-target-db)
            CREATE_TARGET_DB="true"
            shift 1
            ;;
        --skip-checksum)
            VERIFY_CHECKSUM="false"
            shift 1
            ;;
        --rto-limit-seconds)
            RTO_LIMIT_SECONDS="$2"
            shift 2
            ;;
        --container)
            PG_CONTAINER="$2"
            shift 2
            ;;
        --report-out)
            REPORT_OUT="$2"
            shift 2
            ;;
        *)
            echo "[restore-pg] ERROR: Unknown argument: $1" >&2
            exit 2
            ;;
    esac
done

# Resolve connection parameters from PG* env vars or DATABASE_ADMIN_URL
if [ -n "${DATABASE_ADMIN_URL:-}" ] && [ -z "${PGHOST:-}" ]; then
    stripped="${DATABASE_ADMIN_URL#postgresql+asyncpg://}"
    stripped="${stripped#postgresql://}"
    creds="${stripped%%@*}"
    host_db="${stripped#*@}"
    host_port="${host_db%%/*}"
    export PGUSER="${PGUSER:-${creds%%:*}}"
    export PGPASSWORD="${PGPASSWORD:-${creds#*:}}"
    export PGHOST="${host_port%%:*}"
    export PGPORT="${PGPORT:-${host_port#*:}}"
    export PGDATABASE="${PGDATABASE:-${host_db#*/}}"
fi

PGHOST="${PGHOST:-postgres}"
PGPORT="${PGPORT:-5432}"
PGUSER="${PGUSER:-postgres}"
PGDATABASE="${PGDATABASE:-restaurant_saas}"
TARGET_DB="${TARGET_DB:-${PGDATABASE}}"
export PGHOST PGPORT PGUSER PGDATABASE

# Validate target DB identifier to prevent SQL injection
if ! printf '%s' "${TARGET_DB}" | grep -Eq '^[a-z][a-z0-9_]{0,62}$'; then
    echo "[restore-pg] ERROR: Invalid target database identifier '${TARGET_DB}'." >&2
    exit 2
fi

if [ -z "${BACKUP_FILE}" ]; then
    BACKUP_FILE="$(find "${BACKUP_DIR}/full" "${BACKUP_DIR}/hourly" -maxdepth 1 -type f -name '*.dump' 2>/dev/null | sort | tail -n 1 || true)"
fi
if [ -z "${BACKUP_FILE}" ] || [ ! -f "${BACKUP_FILE}" ]; then
    echo "[restore-pg] ERROR: Backup file not found: '${BACKUP_FILE}'." >&2
    exit 1
fi

USE_DOCKER="false"
if [ -n "${PG_CONTAINER}" ] && command -v docker >/dev/null 2>&1; then
    USE_DOCKER="true"
elif ! command -v pg_restore >/dev/null 2>&1; then
    echo "[restore-pg] ERROR: pg_restore not found in PATH and PG_CONTAINER is not set." >&2
    exit 1
fi

run_psql_db() {
    local db="$1"
    shift
    if [ "${USE_DOCKER}" = "true" ]; then
        docker exec -e "PGPASSWORD=${PGPASSWORD:-}" "${PG_CONTAINER}" \
            psql -U "${PGUSER}" -d "${db}" -v ON_ERROR_STOP=1 "$@"
    else
        psql -h "${PGHOST}" -p "${PGPORT}" -U "${PGUSER}" -d "${db}" -v ON_ERROR_STOP=1 "$@"
    fi
}

compute_sha256() {
    local file="$1"
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "${file}" | awk '{print $1}'
    elif command -v shasum >/dev/null 2>&1; then
        shasum -a 256 "${file}" | awk '{print $1}'
    else
        openssl dgst -sha256 "${file}" | awk '{print $NF}'
    fi
}

START_EPOCH="$(date -u +%s)"
echo "[restore-pg] Starting timed restore drill: archive=${BACKUP_FILE} target_db=${TARGET_DB} (RTO limit=${RTO_LIMIT_SECONDS}s)..."

# 1. Verify SHA-256 checksum
CHECKSUM_FILE="${BACKUP_FILE}.sha256"
if [ "${VERIFY_CHECKSUM}" = "true" ]; then
    if [ ! -f "${CHECKSUM_FILE}" ]; then
        echo "[restore-pg] ERROR: Missing checksum file ${CHECKSUM_FILE}." >&2
        exit 1
    fi
    EXPECTED_SHA="$(awk '{print $1}' "${CHECKSUM_FILE}")"
    ACTUAL_SHA="$(compute_sha256 "${BACKUP_FILE}")"
    if [ "${EXPECTED_SHA}" != "${ACTUAL_SHA}" ]; then
        echo "[restore-pg] ERROR: SHA-256 checksum mismatch (expected=${EXPECTED_SHA}, actual=${ACTUAL_SHA})." >&2
        exit 1
    fi
    echo "[restore-pg] SHA-256 checksum verified (${ACTUAL_SHA})."
fi

# 2. Verify pg_restore table of contents
if [ "${USE_DOCKER}" = "true" ]; then
    docker exec -i "${PG_CONTAINER}" pg_restore --list < "${BACKUP_FILE}" >/dev/null
else
    pg_restore --list "${BACKUP_FILE}" >/dev/null
fi

# 3. Optionally recreate target database cleanly
if [ "${CREATE_TARGET_DB}" = "true" ]; then
    run_psql_db "postgres" -c "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '${TARGET_DB}' AND pid <> pg_backend_pid();" >/dev/null
    run_psql_db "postgres" -c "DROP DATABASE IF EXISTS \"${TARGET_DB}\";" >/dev/null
    run_psql_db "postgres" -c "CREATE DATABASE \"${TARGET_DB}\";" >/dev/null
    run_psql_db "${TARGET_DB}" -c "CREATE EXTENSION IF NOT EXISTS pgcrypto;" >/dev/null
fi

# 4. Restore backup archive into target database
RESTORE_FLAGS="--no-owner --no-privileges --exit-on-error"
if [ "${CREATE_TARGET_DB}" != "true" ]; then
    RESTORE_FLAGS="--clean --if-exists ${RESTORE_FLAGS}"
fi

if [ "${USE_DOCKER}" = "true" ]; then
    # shellcheck disable=SC2086
    docker exec -i -e "PGPASSWORD=${PGPASSWORD:-}" "${PG_CONTAINER}" \
        pg_restore -U "${PGUSER}" -d "${TARGET_DB}" ${RESTORE_FLAGS} < "${BACKUP_FILE}"
else
    # shellcheck disable=SC2086
    pg_restore -h "${PGHOST}" -p "${PGPORT}" -U "${PGUSER}" -d "${TARGET_DB}" \
        ${RESTORE_FLAGS} "${BACKUP_FILE}"
fi

# Re-grant least-privilege application role DML permissions if restaurant_app exists
APP_USER="${POSTGRES_APP_USER:-restaurant_app}"
run_psql_db "${TARGET_DB}" -c "
DO \$\$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '${APP_USER}') THEN
        EXECUTE format('GRANT CONNECT ON DATABASE %I TO %I', current_database(), '${APP_USER}');
        EXECUTE format('GRANT USAGE ON SCHEMA public TO %I', '${APP_USER}');
        EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO %I', '${APP_USER}');
        EXECUTE format('GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO %I', '${APP_USER}');
    END IF;
END \$\$;
" >/dev/null

# 5. Post-restore verification (table counts + FORCE ROW LEVEL SECURITY count)
VERIFY_ROW="$(run_psql_db "${TARGET_DB}" -tA -c "
SELECT
    (SELECT count(*) FROM tenants) || ',' ||
    (SELECT count(*) FROM users) || ',' ||
    (SELECT count(*) FROM tables) || ',' ||
    (SELECT count(*) FROM menu_items) || ',' ||
    (SELECT count(*) FROM orders) || ',' ||
    (SELECT count(*) FROM order_items) || ',' ||
    (SELECT count(*) FROM bills) || ',' ||
    (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'public' AND c.relkind = 'r' AND c.relforcerowsecurity = true);
")"

END_EPOCH="$(date -u +%s)"
RTO_SECONDS="$((END_EPOCH - START_EPOCH))"

echo "[restore-pg] Post-restore counts (tenants,users,tables,menu_items,orders,order_items,bills,rls_forced_tables): ${VERIFY_ROW}"
echo "[restore-pg] Measured RTO: ${RTO_SECONDS}s (NFR-9 limit: ${RTO_LIMIT_SECONDS}s)"

if [ -n "${REPORT_OUT}" ]; then
    mkdir -p "$(dirname "${REPORT_OUT}")"
    cat > "${REPORT_OUT}" <<EOF
# PostgreSQL Timed Restore Drill Report (NFR-9)

- **Timestamp (UTC):** $(date -u +%Y-%m-%dT%H:%M:%SZ)
- **Backup Archive:** \`$(basename "${BACKUP_FILE}")\`
- **Target Database:** \`${TARGET_DB}\`
- **Measured RTO:** \`${RTO_SECONDS}s\` (Target: \`<= ${RTO_LIMIT_SECONDS}s / 30 min\`)
- **Post-Restore Verification (tenants,users,tables,menu_items,orders,order_items,bills,rls_forced_tables):** \`${VERIFY_ROW}\`
- **Verdict:** **$( [ "${RTO_SECONDS}" -le "${RTO_LIMIT_SECONDS}" ] && echo "PASS" || echo "FAIL" )**
EOF
fi

if [ "${RTO_SECONDS}" -gt "${RTO_LIMIT_SECONDS}" ]; then
    echo "[restore-pg] FAIL: RTO ${RTO_SECONDS}s exceeded NFR-9 limit of ${RTO_LIMIT_SECONDS}s." >&2
    exit 1
fi

echo "[restore-pg] PASS: Restore completed in ${RTO_SECONDS}s (<= ${RTO_LIMIT_SECONDS}s NFR-9 target)."
