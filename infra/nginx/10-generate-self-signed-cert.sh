#!/bin/sh
set -eu

# Auto-generates a local self-signed TLS certificate on first startup (or whenever the
# requested SAN list changes, e.g. when LAN_IP or EXTRA_CERT_SAN is updated for Day 18
# smartphone QR testing over https://<local-ip>/qr/:token).
# Used by nginx:1.27-alpine /docker-entrypoint.d/ hook so `docker compose up` works out-of-the-box.

CERT_DIR="/etc/nginx/certs"
CERT_FILE="${CERT_DIR}/server.crt"
KEY_FILE="${CERT_DIR}/server.key"
SAN_STATE_FILE="${CERT_DIR}/san.txt"

mkdir -p "${CERT_DIR}"

SAN="DNS:localhost,IP:127.0.0.1"
if [ -n "${LAN_IP:-}" ]; then
    case "${LAN_IP}" in
        IP:*|DNS:*) SAN="${SAN},${LAN_IP}" ;;
        *)          SAN="${SAN},IP:${LAN_IP}" ;;
    esac
fi
if [ -n "${EXTRA_CERT_SAN:-}" ]; then
    SAN="${SAN},${EXTRA_CERT_SAN}"
fi

if [ -f "${CERT_FILE}" ] && [ -f "${KEY_FILE}" ] && [ -f "${SAN_STATE_FILE}" ]; then
    CURRENT_SAN="$(cat "${SAN_STATE_FILE}")"
    if [ "${CURRENT_SAN}" = "${SAN}" ]; then
        echo "[nginx-tls] Existing TLS certificate matches SAN (${SAN}); skipping generation."
        exit 0
    fi
    echo "[nginx-tls] SAN changed ('${CURRENT_SAN}' -> '${SAN}'); regenerating certificate..."
elif [ -f "${CERT_FILE}" ] && [ -f "${KEY_FILE}" ] && [ -z "${LAN_IP:-}" ] && [ -z "${EXTRA_CERT_SAN:-}" ]; then
    echo "[nginx-tls] Existing TLS certificate found at ${CERT_FILE}; skipping generation."
    printf '%s' "${SAN}" > "${SAN_STATE_FILE}"
    exit 0
fi

echo "[nginx-tls] Generating self-signed local/LAN TLS certificate (SAN: ${SAN})..."
openssl req -x509 -nodes -newkey rsa:2048 -sha256 -days 365 \
    -keyout "${KEY_FILE}" \
    -out "${CERT_FILE}" \
    -subj "/CN=localhost/O=RestaurantSaaS-LocalDev" \
    -addext "subjectAltName=${SAN}" \
    -addext "basicConstraints=critical,CA:FALSE" \
    -addext "keyUsage=digitalSignature,keyEncipherment" \
    -addext "extendedKeyUsage=serverAuth"

chmod 600 "${KEY_FILE}"
chmod 644 "${CERT_FILE}"
printf '%s' "${SAN}" > "${SAN_STATE_FILE}"
echo "[nginx-tls] Self-signed TLS certificate created successfully (SAN: ${SAN})."
