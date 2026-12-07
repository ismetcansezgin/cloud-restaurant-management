# =============================================================================
# Order & Customer QR Service Dockerfile (Day 04)
# Build from repository root:
#   docker build -f services/order-service/Dockerfile -t order-service:dev .
# =============================================================================

ARG BASE_IMAGE=restaurant-saas-base:dev
FROM ${BASE_IMAGE}

ARG SERVICE_DIR=order-service
ENV SERVICE_MODULE="app.main:app" \
    SERVICE_PORT="8003" \
    PYTHONPATH="/app/services:/app/services/${SERVICE_DIR}"

USER root
COPY services/shared /app/services/shared
COPY services/${SERVICE_DIR} /app/services/${SERVICE_DIR}
RUN chown -R appuser:appgroup /app/services
USER appuser

WORKDIR /app/services/${SERVICE_DIR}
EXPOSE 8003

HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${SERVICE_PORT}/api/v1/orders/healthz" || exit 1
