#!/usr/bin/env sh
set -eu

# =============================================================================
# Shared Service Runner Template (Day 03)
#
# Modes:
#   SERVICE_MODE=http   (default) -> launches FastAPI app via uvicorn
#   SERVICE_MODE=worker           -> launches background daemon (e.g. stock-worker)
#
# If explicit arguments are passed (e.g. `docker compose run ... pytest`),
# they are executed directly via `exec "$@"`.
# =============================================================================

if [ "$#" -gt 0 ]; then
    exec "$@"
fi

MODE="${SERVICE_MODE:-http}"
ENV_NAME="${APP_ENV:-development}"

if [ "${MODE}" = "worker" ]; then
    if [ -z "${WORKER_MODULE:-}" ]; then
        echo "[run-service] ERROR: WORKER_MODULE must be set when SERVICE_MODE=worker" >&2
        exit 1
    fi
    echo "[run-service] Starting worker module '${WORKER_MODULE}' (env=${ENV_NAME})..."
    exec python -m "${WORKER_MODULE}"
fi

MODULE="${SERVICE_MODULE:-app.main:app}"
HOST="${SERVICE_HOST:-0.0.0.0}"
PORT="${SERVICE_PORT:-8000}"
LOG_LVL="$(printf '%s' "${LOG_LEVEL:-info}" | tr '[:upper:]' '[:lower:]')"

if [ "${ENV_NAME}" = "development" ] && [ "${UVICORN_RELOAD:-false}" = "true" ]; then
    echo "[run-service] Starting ${MODULE} on ${HOST}:${PORT} (dev reload)..."
    exec uvicorn "${MODULE}" \
        --host "${HOST}" \
        --port "${PORT}" \
        --log-level "${LOG_LVL}" \
        --proxy-headers \
        --forwarded-allow-ips="*" \
        --reload
fi

WORKERS="${UVICORN_WORKERS:-1}"
echo "[run-service] Starting ${MODULE} on ${HOST}:${PORT} (workers=${WORKERS}, env=${ENV_NAME})..."
exec uvicorn "${MODULE}" \
    --host "${HOST}" \
    --port "${PORT}" \
    --workers "${WORKERS}" \
    --log-level "${LOG_LVL}" \
    --proxy-headers \
    --forwarded-allow-ips="*"
