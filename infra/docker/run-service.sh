#!/usr/bin/env sh
set -eu

# =============================================================================
# Shared Service Runner Template (Day 03–10)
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

    RESOLVED_MODULE=""
    for candidate in "${WORKER_MODULE}" "app.worker" "app.main"; do
        if python -c "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec(sys.argv[1]) else 1)" "${candidate}" 2>/dev/null; then
            RESOLVED_MODULE="${candidate}"
            break
        fi
    done

    if [ -n "${RESOLVED_MODULE}" ]; then
        echo "[run-service] Starting worker module '${RESOLVED_MODULE}' (env=${ENV_NAME})..."
        exec python -m "${RESOLVED_MODULE}"
    fi

    if [ "${WORKER_WAIT_IF_MISSING:-false}" = "true" ]; then
        echo "[run-service] Worker module '${WORKER_MODULE}' not implemented yet; entering standby mode (SIGTERM-safe)."
        exec python -c "import signal, sys, time; signal.signal(signal.SIGTERM, lambda *_: sys.exit(0)); signal.signal(signal.SIGINT, lambda *_: sys.exit(0)); [time.sleep(30) for _ in iter(int, 1)]"
    fi

    echo "[run-service] ERROR: Worker module '${WORKER_MODULE}' not found on PYTHONPATH=${PYTHONPATH:-}" >&2
    exit 1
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
GRACEFUL_TIMEOUT="${UVICORN_GRACEFUL_SHUTDOWN_TIMEOUT:-25}"
echo "[run-service] Starting ${MODULE} on ${HOST}:${PORT} (workers=${WORKERS}, graceful_timeout=${GRACEFUL_TIMEOUT}s, env=${ENV_NAME})..."
exec uvicorn "${MODULE}" \
    --host "${HOST}" \
    --port "${PORT}" \
    --workers "${WORKERS}" \
    --timeout-graceful-shutdown "${GRACEFUL_TIMEOUT}" \
    --log-level "${LOG_LVL}" \
    --proxy-headers \
    --forwarded-allow-ips="*"
