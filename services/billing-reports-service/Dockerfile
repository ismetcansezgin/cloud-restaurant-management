# =============================================================================
# Billing & Revenue Reports Slim Multi-Stage Dockerfile (Day 22 Hardening)
# Build from repository root:
#   docker build -f services/billing-reports-service/Dockerfile -t billing-reports-service:dev .
# =============================================================================

ARG BASE_IMAGE=restaurant-saas-base:dev

# Stage 1: Stage clean Python sources without bytecode or root chown bloat
FROM python:3.12-slim AS source
ARG SERVICE_DIR=billing-reports-service
COPY services/shared /app/services/shared
COPY services/${SERVICE_DIR} /app/services/${SERVICE_DIR}
RUN find /app/services -type d -name "__pycache__" -prune -exec rm -rf {} + \
    && find /app/services -type f -name "*.py[co]" -delete

# Stage 2: Slim non-root production runtime image (UID 10001)
FROM ${BASE_IMAGE} AS runtime
ARG SERVICE_DIR=billing-reports-service
ENV SERVICE_MODULE="app.main:app" \
    SERVICE_PORT="8004" \
    PYTHONPATH="/app/services:/app/services/${SERVICE_DIR}"

COPY --from=source --chown=appuser:appgroup /app/services /app/services

USER appuser
WORKDIR /app/services/${SERVICE_DIR}
EXPOSE 8004

HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${SERVICE_PORT}/api/v1/bills/healthz" || exit 1
