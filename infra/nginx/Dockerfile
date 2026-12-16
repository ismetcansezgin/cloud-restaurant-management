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
# Stage 2: Nginx 1.27 TLS 1.3 Gateway + Static SPA / Vite Dev Proxy Switcher
# =============================================================================
FROM nginx:1.27-alpine

RUN apk add --no-cache openssl curl \
    && mkdir -p /etc/nginx/certs /etc/nginx/frontend-modes /etc/nginx/conf.d /usr/share/nginx/html

COPY --from=frontend-builder /app/frontend/dist/ /usr/share/nginx/html/
COPY infra/nginx/10-generate-self-signed-cert.sh /docker-entrypoint.d/10-generate-self-signed-cert.sh
COPY infra/nginx/15-configure-frontend-mode.sh /docker-entrypoint.d/15-configure-frontend-mode.sh
COPY infra/nginx/frontend-modes/frontend-static.conf /etc/nginx/frontend-modes/frontend-static.conf
COPY infra/nginx/frontend-modes/frontend-vite.conf.template /etc/nginx/frontend-modes/frontend-vite.conf.template

RUN chmod +x /docker-entrypoint.d/10-generate-self-signed-cert.sh \
             /docker-entrypoint.d/15-configure-frontend-mode.sh \
    && cp /etc/nginx/frontend-modes/frontend-static.conf /etc/nginx/conf.d/frontend-active.conf

ENV NGINX_FRONTEND_MODE=static \
    NGINX_FRONTEND_UPSTREAM=http://frontend:5173

EXPOSE 80 443
