#!/bin/sh
set -eu

# Auto-generates a local self-signed TLS certificate on first startup if none exists.
# Used by nginx:1.27-alpine /docker-entrypoint.d/ hook so `docker compose up` works out-of-the-box.

CERT_DIR="/etc/nginx/certs"
CERT_FILE="${CERT_DIR}/server.crt"
KEY_FILE="${CERT_DIR}/server.key"

mkdir -p "${CERT_DIR}"

if [ -f "${CERT_FILE}" ] && [ -f "${KEY_FILE}" ]; then
    echo "[nginx-tls] Existing TLS certificate found at ${CERT_FILE}; skipping generation."
    exit 0
fi

SAN="DNS:localhost,IP:127.0.0.1"
if [ -n "${EXTRA_CERT_SAN:-}" ]; then
    SAN="${SAN},${EXTRA_CERT_SAN}"
fi

echo "[nginx-tls] Generating self-signed local dev TLS certificate (SAN: ${SAN})..."
openssl req -x509 -nodes -newkey rsa:2048 -sha256 -days 365 \
    -keyout "${KEY_FILE}" \
    -out "${CERT_FILE}" \
    -subj "/CN=localhost/O=RestaurantSaaS-LocalDev" \
    -addext "subjectAltName=${SAN}" \
    -addext "keyUsage=digitalSignature,keyEncipherment" \
    -addext "extendedKeyUsage=serverAuth"

chmod 600 "${KEY_FILE}"
chmod 644 "${CERT_FILE}"
echo "[nginx-tls] Self-signed TLS certificate created successfully."
