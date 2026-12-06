#!/usr/bin/env python3
"""Gateway & Backend Verification Script (Day 03–04).

Validates:
- HTTP -> HTTPS 301 redirect
- Strict TLS 1.3 enforcement (TLS 1.2 rejected per NFR-5)
- All backend microservice /healthz and /readyz routes through Nginx
- Authenticated WSS /ws upgrade through Nginx to realtime-gateway

Usage:
    docker compose up -d --build
    python scripts/verify_nginx_routing.py
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import os
import socket
import ssl
import sys
import time
from uuid import uuid4

HOST = os.getenv("GATEWAY_HOST", "localhost")
HTTP_PORT = int(os.getenv("NGINX_HTTP_PORT", "80"))
HTTPS_PORT = int(os.getenv("NGINX_HTTPS_PORT", "443"))
JWT_SECRET_KEY = os.getenv("JWT_SECRET_KEY", "change_me_generate_32_byte_hex_secret")

EXPECTED_HEALTH_ROUTES: list[tuple[str, str]] = [
    ("/healthz", "nginx-gateway"),
    ("/api/v1/auth/healthz", "auth-service"),
    ("/api/v1/menu/healthz", "menu-stock-service"),
    ("/api/v1/orders/healthz", "order-service"),
    ("/api/v1/bills/healthz", "billing-reports-service"),
    ("/ws/healthz", "realtime-gateway"),
]

EXPECTED_READY_ROUTES: list[tuple[str, str]] = [
    ("/api/v1/auth/readyz", "auth-service"),
    ("/api/v1/orders/readyz", "order-service"),
    ("/api/v1/bills/readyz", "billing-reports-service"),
    ("/ws/readyz", "realtime-gateway"),
]


def _tls13_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.maximum_version = ssl.TLSVersion.TLSv1_3
    return ctx


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _make_hs256_ws_token(secret: str) -> str:
    now = int(time.time())
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "sub": str(uuid4()),
        "tenant_id": str(uuid4()),
        "role": "waiter",
        "type": "access",
        "jti": str(uuid4()),
        "iat": now,
        "exp": now + 300,
    }
    signing_input = (
        f"{_b64url(json.dumps(header, separators=(',', ':')).encode('utf-8'))}."
        f"{_b64url(json.dumps(payload, separators=(',', ':')).encode('utf-8'))}"
    )
    signature = hmac.new(
        secret.encode("utf-8"),
        signing_input.encode("ascii"),
        hashlib.sha256,
    ).digest()
    return f"{signing_input}.{_b64url(signature)}"


def check_http_redirect() -> None:
    conn = http.client.HTTPConnection(HOST, HTTP_PORT, timeout=5)
    conn.request("GET", "/api/v1/auth/healthz")
    resp = conn.getresponse()
    location = resp.getheader("Location", "")
    conn.close()
    assert resp.status == 301 and location.startswith("https://"), (
        f"Expected 301 redirect to https://, got {resp.status} Location={location!r}"
    )
    print(f"[PASS] HTTP {HTTP_PORT} -> HTTPS redirect ({resp.status} {location})")


def check_tls12_rejected() -> None:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    try:
        with socket.create_connection((HOST, HTTPS_PORT), timeout=5) as sock:
            with ctx.wrap_socket(sock, server_hostname=HOST):
                raise AssertionError("TLS 1.2 handshake unexpectedly succeeded (NFR-5 violation)")
    except ssl.SSLError:
        print("[PASS] TLS 1.2 rejected (strict TLS 1.3 enforced per NFR-5)")


def _check_json_routes(routes: list[tuple[str, str]], *, label: str) -> None:
    ctx = _tls13_context()
    for path, expected_service in routes:
        conn = http.client.HTTPSConnection(HOST, HTTPS_PORT, context=ctx, timeout=5)
        conn.request("GET", path)
        resp = conn.getresponse()
        body = resp.read().decode("utf-8")
        tls_ver = conn.sock.version() if conn.sock else "unknown"
        conn.close()
        assert resp.status == 200, f"{path}: expected 200, got {resp.status} ({body})"
        data = json.loads(body)
        assert data.get("service") == expected_service, (
            f"{path}: expected service={expected_service!r}, got {data!r}"
        )
        assert data.get("status") == "ok", f"{path}: expected status='ok', got {data!r}"
        assert tls_ver == "TLSv1.3", f"{path}: expected TLSv1.3, got {tls_ver}"
        print(f"[PASS] {tls_ver} [{label}] GET {path} -> {expected_service}")


def check_wss_upgrade() -> None:
    ctx = _tls13_context()
    ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
    ws_token = _make_hs256_ws_token(JWT_SECRET_KEY)
    raw_req = (
        f"GET /ws?token={ws_token}&channels=kds,tables HTTP/1.1\r\n"
        f"Host: {HOST}\r\n"
        f"Upgrade: websocket\r\n"
        f"Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {ws_key}\r\n"
        f"Sec-WebSocket-Version: 13\r\n\r\n"
    ).encode("ascii")

    with socket.create_connection((HOST, HTTPS_PORT), timeout=5) as sock:
        with ctx.wrap_socket(sock, server_hostname=HOST) as tls_sock:
            tls_sock.sendall(raw_req)
            header_chunk = tls_sock.recv(4096).decode("utf-8", errors="replace")
            status_line = header_chunk.splitlines()[0] if header_chunk else ""
            assert "101" in status_line, (
                f"Expected HTTP 101 Switching Protocols, got: {status_line!r}"
            )
            print(f"[PASS] {tls_sock.version()} WSS /ws upgrade succeeded ({status_line})")


def main() -> int:
    check_http_redirect()
    check_tls12_rejected()
    _check_json_routes(EXPECTED_HEALTH_ROUTES, label="healthz")
    _check_json_routes(EXPECTED_READY_ROUTES, label="readyz")
    check_wss_upgrade()
    print("\nAll Day 04 Nginx TLS 1.3 + backend /healthz, /readyz & WSS /ws checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
