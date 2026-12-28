#!/usr/bin/env bash
set -euo pipefail

# =============================================================================
# Day 26 PostgreSQL Backup Script (NFR-9: RPO <= 1h, RTO <= 30m)
#
# Supports two modes:
#   --mode full        Daily logical custom-format pg_dump backup (+ SHA-256 + metadata)
#   --mode incremental Hourly WAL switch + incremental custom-format snapshot
#
# Works both natively (inside Kubernetes CronJob `postgres:16-alpine` pods or
# hosts with pg_dump/psql) and via Docker (`PG_CONTAINER=restaurant-postgres`).
# Never prints database credentials to stdout/stderr.
# =============================================================================

MODE="${BACKUP_MODE:-full}"
BACKUP_DIR="${BACKUP_DIR:-/tmp/pg-backups}"
RETENTION_DAYS="${BACKUP_RETENTION_DAYS:-30}"
HOURLY_RETENTION_HOURS="${HOURLY_RETENTION_HOURS:-72}"
PG_CONTAINER="${PG_CONTAINER:-}"

while [ "$#" -gt 0 ]; do
    case "$1" in
        --mode)
            MODE="$2"
            shift 2
            ;;
        --backup-dir)
            BACKUP_DIR="$2"
            shift 2
            ;;
        --retention-days)
            RETENTION_DAYS="$2"
            shift 2
            ;;
        --hourly-retention-hours)
            HOURLY_RETENTION_HOURS="$2"
            shift 2
            ;;
        --container)
            PG_CONTAINER="$2"
            shift 2
            ;;
        *)
            echo "[backup-pg] ERROR: Unknown argument: $1" >&2
            exit 2
            ;;
    esac
done

case "${MODE}" in
    full|incremental) ;;
    *)
        echo "[backup-pg] ERROR: Unsupported --mode '${MODE}' (use 'full' or 'incremental')." >&2
        exit 2
        ;;
esac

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
export PGHOST PGPORT PGUSER PGDATABASE

USE_DOCKER="false"
if [ -n "${PG_CONTAINER}" ] && command -v docker >/dev/null 2>&1; then
    USE_DOCKER="true"
elif ! command -v pg_dump >/dev/null 2>&1; then
    echo "[backup-pg] ERROR: pg_dump not found in PATH and PG_CONTAINER is not set." >&2
    exit 1
fi

run_psql() {
    if [ "${USE_DOCKER}" = "true" ]; then
        docker exec -e "PGPASSWORD=${PGPASSWORD:-}" "${PG_CONTAINER}" \
            psql -U "${PGUSER}" -d "${PGDATABASE}" -v ON_ERROR_STOP=1 "$@"
    else
        psql -h "${PGHOST}" -p "${PGPORT}" -U "${PGUSER}" -d "${PGDATABASE}" -v ON_ERROR_STOP=1 "$@"
    fi
}

run_pg_dump_to_file() {
    local dest="$1"
    if [ "${USE_DOCKER}" = "true" ]; then
        docker exec -e "PGPASSWORD=${PGPASSWORD:-}" "${PG_CONTAINER}" \
            pg_dump -U "${PGUSER}" -d "${PGDATABASE}" \
            --format=custom --compress=6 --no-owner --no-privileges > "${dest}"
    else
        pg_dump -h "${PGHOST}" -p "${PGPORT}" -U "${PGUSER}" -d "${PGDATABASE}" \
            --format=custom --compress=6 --no-owner --no-privileges --file="${dest}"
    fi
}

verify_archive_toc() {
    local archive="$1"
    if [ "${USE_DOCKER}" = "true" ]; then
        docker exec -i "${PG_CONTAINER}" pg_restore --list < "${archive}" >/dev/null
    else
        pg_restore --list "${archive}" >/dev/null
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

SUBDIR="full"
PREFIX="pg_full"
if [ "${MODE}" = "incremental" ]; then
    SUBDIR="hourly"
    PREFIX="pg_incr"
fi

TARGET_DIR="${BACKUP_DIR}/${SUBDIR}"
mkdir -p "${TARGET_DIR}"

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
START_EPOCH="$(date -u +%s)"
ARCHIVE_FILE="${TARGET_DIR}/${PREFIX}_${PGDATABASE}_${STAMP}.dump"
CHECKSUM_FILE="${ARCHIVE_FILE}.sha256"
META_FILE="${ARCHIVE_FILE}.meta.json"

echo "[backup-pg] Starting ${MODE} backup of '${PGDATABASE}' -> ${ARCHIVE_FILE}..."

if [ "${MODE}" = "incremental" ]; then
    # Flush dirty pages and rotate WAL segment when WAL level allows pg_switch_wal()
    run_psql -tAc "CHECKPOINT;" >/dev/null
    run_psql -tAc "SELECT CASE WHEN current_setting('wal_level') <> 'minimal' THEN pg_switch_wal()::text ELSE 'minimal' END;" >/dev/null || true
fi

run_pg_dump_to_file "${ARCHIVE_FILE}"

if [ ! -s "${ARCHIVE_FILE}" ]; then
    echo "[backup-pg] ERROR: Backup archive is empty: ${ARCHIVE_FILE}" >&2
    rm -f "${ARCHIVE_FILE}"
    exit 1
fi

verify_archive_toc "${ARCHIVE_FILE}"

SHA256="$(compute_sha256 "${ARCHIVE_FILE}")"
printf '%s  %s\n' "${SHA256}" "$(basename "${ARCHIVE_FILE}")" > "${CHECKSUM_FILE}"

END_EPOCH="$(date -u +%s)"
DURATION_SECONDS="$((END_EPOCH - START_EPOCH))"
SIZE_BYTES="$(wc -c < "${ARCHIVE_FILE}" | tr -d '[:space:]')"

cat > "${META_FILE}" <<EOF
{
  "mode": "${MODE}",
  "database": "${PGDATABASE}",
  "timestamp_utc": "${STAMP}",
  "archive_file": "$(basename "${ARCHIVE_FILE}")",
  "size_bytes": ${SIZE_BYTES},
  "sha256": "${SHA256}",
  "duration_seconds": ${DURATION_SECONDS}
}
EOF

# Enforce retention policy
if [ "${MODE}" = "full" ]; then
    find "${TARGET_DIR}" -maxdepth 1 -type f -name "pg_full_*.dump*" -mtime "+${RETENTION_DAYS}" -delete 2>/dev/null || true
else
    RETENTION_MINUTES="$((HOURLY_RETENTION_HOURS * 60))"
    find "${TARGET_DIR}" -maxdepth 1 -type f -name "pg_incr_*.dump*" -mmin "+${RETENTION_MINUTES}" -delete 2>/dev/null || true
fi

echo "[backup-pg] PASS: mode=${MODE} file=${ARCHIVE_FILE} size=${SIZE_BYTES}B duration=${DURATION_SECONDS}s sha256=${SHA256}"
