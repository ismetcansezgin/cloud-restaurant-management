#!/bin/sh
set -eu

# Configures Nginx frontend delivery mode before startup (Day 14):
#   NGINX_FRONTEND_MODE=static (default): serve built Vite SPA from /usr/share/nginx/html
#   NGINX_FRONTEND_MODE=vite|proxy:       reverse-proxy / + HMR WS to NGINX_FRONTEND_UPSTREAM

MODE="${NGINX_FRONTEND_MODE:-static}"
UPSTREAM="${NGINX_FRONTEND_UPSTREAM:-http://frontend:5173}"
MODES_DIR="/etc/nginx/frontend-modes"
TARGET_CONF="/etc/nginx/conf.d/frontend-active.conf"

mkdir -p /etc/nginx/conf.d

case "${MODE}" in
    static)
        cp "${MODES_DIR}/frontend-static.conf" "${TARGET_CONF}"
        echo "[nginx-frontend] Active mode: static SPA (/usr/share/nginx/html -> https://localhost)"
        ;;
    vite|proxy)
        case "${UPSTREAM}" in
            http://*|https://*) ;;
            *)
                echo "[nginx-frontend] ERROR: NGINX_FRONTEND_UPSTREAM must start with http:// or https:// (got '${UPSTREAM}')" >&2
                exit 1
                ;;
        esac
        if printf '%s' "${UPSTREAM}" | grep -q '[;[:space:]]'; then
            echo "[nginx-frontend] ERROR: NGINX_FRONTEND_UPSTREAM contains forbidden whitespace or ';'." >&2
            exit 1
        fi
        sed "s|__NGINX_FRONTEND_UPSTREAM__|${UPSTREAM}|g" \
            "${MODES_DIR}/frontend-vite.conf.template" > "${TARGET_CONF}"
        echo "[nginx-frontend] Active mode: vite dev proxy (${UPSTREAM} -> https://localhost)"
        ;;
    *)
        echo "[nginx-frontend] ERROR: Unsupported NGINX_FRONTEND_MODE='${MODE}'. Use 'static' or 'vite'." >&2
        exit 1
        ;;
esac
