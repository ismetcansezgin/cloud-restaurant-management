# =============================================================================
# Realtime WebSocket Gateway Dockerfile (Day 04)
# Build from repository root:
#   docker build -f services/realtime-gateway/Dockerfile -t realtime-gateway:dev .
# =============================================================================

ARG BASE_IMAGE=restaurant-saas-base:dev
FROM ${BASE_IMAGE}

ARG SERVICE_DIR=realtime-gateway
ENV SERVICE_MODULE="app.main:app" \
    SERVICE_PORT="8005" \
    PYTHONPATH="/app/services:/app/services/${SERVICE_DIR}"

USER root
COPY services/shared /app/services/shared
COPY services/${SERVICE_DIR} /app/services/${SERVICE_DIR}
RUN chown -R appuser:appgroup /app/services
USER appuser

WORKDIR /app/services/${SERVICE_DIR}
EXPOSE 8005

HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${SERVICE_PORT}/ws/healthz" || exit 1
