# =============================================================================
# Async Stock Deduction Queue Worker Slim Multi-Stage Dockerfile (Day 22)
# Build from repository root:
#   docker build -f services/stock-worker/Dockerfile -t stock-worker:dev .
# =============================================================================

ARG BASE_IMAGE=restaurant-saas-base:dev

# Stage 1: Stage clean worker sources & healthcheck probe without root chown bloat
FROM python:3.12-slim AS source
ARG SERVICE_DIR=stock-worker
COPY infra/docker/worker_healthcheck.py /usr/local/bin/worker_healthcheck.py
COPY services/shared /app/services/shared
COPY services/${SERVICE_DIR} /app/services/${SERVICE_DIR}
RUN chmod 755 /usr/local/bin/worker_healthcheck.py \
    && find /app/services -type d -name "__pycache__" -prune -exec rm -rf {} + \
    && find /app/services -type f -name "*.py[co]" -delete

# Stage 2: Slim non-root production runtime image (UID 10001)
FROM ${BASE_IMAGE} AS runtime
ARG SERVICE_DIR=stock-worker
ENV SERVICE_MODE="worker" \
    WORKER_MODULE="worker" \
    PYTHONPATH="/app/services:/app/services/${SERVICE_DIR}"

COPY --from=source --chmod=755 /usr/local/bin/worker_healthcheck.py /usr/local/bin/worker_healthcheck.py
COPY --from=source --chown=appuser:appgroup /app/services /app/services

USER appuser
WORKDIR /app/services/${SERVICE_DIR}

HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 \
    CMD python /usr/local/bin/worker_healthcheck.py || exit 1
