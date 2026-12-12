# =============================================================================
# Async Stock Deduction Queue Worker Dockerfile (Day 10)
# Build from repository root:
#   docker build -f services/stock-worker/Dockerfile -t stock-worker:dev .
# =============================================================================

ARG BASE_IMAGE=restaurant-saas-base:dev
FROM ${BASE_IMAGE}

ARG SERVICE_DIR=stock-worker
ENV SERVICE_MODE="worker" \
    WORKER_MODULE="worker" \
    PYTHONPATH="/app/services:/app/services/${SERVICE_DIR}"

USER root
COPY services/shared /app/services/shared
COPY services/${SERVICE_DIR} /app/services/${SERVICE_DIR}
RUN chown -R appuser:appgroup /app/services
USER appuser

WORKDIR /app/services/${SERVICE_DIR}

HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=3 \
    CMD python -c "import os, pathlib, sys, time; p = pathlib.Path(os.getenv('WORKER_HEARTBEAT_PATH', '/tmp/stock-worker-heartbeat')); sys.exit(0 if p.exists() and (time.time() - p.stat().st_mtime) < 60 else 1)"
