# =============================================================================
# Stage 1: Build Frontend SPA bundle (Node 22.21.0 pinned in frontend/.node-version)
# Leaving VITE_API_BASE_URL and VITE_WS_URL empty by default lets frontend/src/lib/env.ts
# resolve same-origin URLs dynamically (https://<host>/api/v1 and wss://<host>/ws).
# =============================================================================
FROM node:22.21.0-alpine AS frontend-builder

WORKDIR /app/frontend

COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci

COPY frontend/index.html frontend/postcss.config.js frontend/tailwind.config.ts frontend/vite.config.ts ./
COPY frontend/tsconfig.json frontend/tsconfig.app.json frontend/tsconfig.node.json ./
COPY frontend/src ./src

ARG VITE_API_BASE_URL=""
ARG VITE_WS_URL=""
ARG VITE_ENABLE_WS_DEBUG="false"
ENV VITE_API_BASE_URL=${VITE_API_BASE_URL} \
    VITE_WS_URL=${VITE_WS_URL} \
    VITE_ENABLE_WS_DEBUG=${VITE_ENABLE_WS_DEBUG}

RUN npm run build

# =============================================================================
# Stage 2: Standalone Non-Root Production Frontend SPA Nginx Image (Day 22 / K8s)
# Build for Kubernetes Deployment:
#   docker build -f infra/nginx/Dockerfile --target frontend-production -t restaurant-frontend:prod .
# =============================================================================
FROM nginx:1.27-alpine AS frontend-production

RUN apk add --no-cache curl \
    && rm -f /etc/nginx/conf.d/default.conf /docker-entrypoint.d/10-listen-on-ipv6-by-default.sh \
    && mkdir -p /etc/nginx/frontend-modes /usr/share/nginx/html /var/cache/nginx /var/log/nginx /tmp/nginx

COPY --from=frontend-builder /app/frontend/dist/ /usr/share/nginx/html/
COPY infra/nginx/frontend-prod.conf /etc/nginx/nginx.conf
COPY infra/nginx/frontend-modes/frontend-static.conf /etc/nginx/frontend-modes/frontend-static.conf

RUN chown -R nginx:nginx /etc/nginx/frontend-modes /usr/share/nginx/html \
                         /var/cache/nginx /var/log/nginx /tmp/nginx

USER nginx

EXPOSE 8080

HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8080/healthz || exit 1

# =============================================================================
# Stage 3 (Default): Non-Root Nginx 1.27 TLS 1.3 Gateway + Static SPA / Vite Proxy
# =============================================================================
FROM nginx:1.27-alpine AS gateway

RUN apk add --no-cache openssl curl \
    && rm -f /etc/nginx/conf.d/default.conf /docker-entrypoint.d/10-listen-on-ipv6-by-default.sh \
    && mkdir -p /etc/nginx/certs /etc/nginx/frontend-modes /etc/nginx/conf.d \
                /usr/share/nginx/html /var/cache/nginx /var/log/nginx /tmp/nginx

COPY --from=frontend-builder /app/frontend/dist/ /usr/share/nginx/html/
COPY infra/nginx/10-generate-self-signed-cert.sh /docker-entrypoint.d/10-generate-self-signed-cert.sh
COPY infra/nginx/15-configure-frontend-mode.sh /docker-entrypoint.d/15-configure-frontend-mode.sh
COPY infra/nginx/frontend-modes/frontend-static.conf /etc/nginx/frontend-modes/frontend-static.conf
COPY infra/nginx/frontend-modes/frontend-vite.conf.template /etc/nginx/frontend-modes/frontend-vite.conf.template

RUN chmod +x /docker-entrypoint.d/10-generate-self-signed-cert.sh \
             /docker-entrypoint.d/15-configure-frontend-mode.sh \
    && cp /etc/nginx/frontend-modes/frontend-static.conf /etc/nginx/conf.d/frontend-active.conf \
    && chown -R nginx:nginx /etc/nginx/certs /etc/nginx/frontend-modes /etc/nginx/conf.d \
                            /usr/share/nginx/html /var/cache/nginx /var/log/nginx /tmp/nginx

ENV NGINX_FRONTEND_MODE=static \
    NGINX_FRONTEND_UPSTREAM=http://frontend:5173

USER nginx

EXPOSE 8080 8443

HEALTHCHECK --interval=10s --timeout=5s --start-period=5s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8080/healthz || exit 1
