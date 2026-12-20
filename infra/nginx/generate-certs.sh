#!/usr/bin/env bash
set -euo pipefail

# Optional host-side helper to generate local self-signed TLS certs manually
# (e.g., when adding a LAN IP for Day 18 smartphone QR testing):
#   ./infra/nginx/generate-certs.sh "192.168.1.42"
#   ./infra/nginx/generate-certs.sh "IP:192.168.1.42,DNS:bistro.local"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CERT_DIR="${SCRIPT_DIR}/certs"
EXTRA_SAN="${1:-}"

mkdir -p "${CERT_DIR}"

SAN="DNS:localhost,IP:127.0.0.1"
if [[ -n "${EXTRA_SAN}" ]]; then
    if [[ "${EXTRA_SAN}" == IP:* || "${EXTRA_SAN}" == DNS:* ]]; then
        SAN="${SAN},${EXTRA_SAN}"
    else
        SAN="${SAN},IP:${EXTRA_SAN}"
    fi
fi

openssl req -x509 -nodes -newkey rsa:2048 -sha256 -days 365 \
    -keyout "${CERT_DIR}/server.key" \
    -out "${CERT_DIR}/server.crt" \
    -subj "/CN=localhost/O=RestaurantSaaS-LocalDev" \
    -addext "subjectAltName=${SAN}" \
    -addext "basicConstraints=critical,CA:FALSE" \
    -addext "keyUsage=digitalSignature,keyEncipherment" \
    -addext "extendedKeyUsage=serverAuth"

chmod 600 "${CERT_DIR}/server.key"
chmod 644 "${CERT_DIR}/server.crt"
echo "Generated local/LAN TLS certs in ${CERT_DIR} (SAN: ${SAN})"
