#!/usr/bin/env python3
"""Gateway & Backend Verification Script (Day 03–09).

Validates:
- HTTP -> HTTPS 301 redirect
- Strict TLS 1.3 enforcement (TLS 1.2 rejected per NFR-5)
- All backend microservice /healthz and /readyz routes through Nginx
- Authenticated WSS /ws TLS 1.3 upgrade + RFC 6455 Sec-WebSocket-Accept handshake
- Bidirectional WebSocket frame delivery (`connected`, repeated `ping` -> `pong` keepalive
  across idle intervals without timeout drops, sub-second round-trip latency per NFR-1)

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
import re
import socket
import ssl
import struct
import sys
import time
from uuid import uuid4

HOST = os.getenv("GATEWAY_HOST", "localhost")
HTTP_PORT = int(os.getenv("NGINX_HTTP_PORT", "80"))
HTTPS_PORT = int(os.getenv("NGINX_HTTPS_PORT", "443"))
JWT_SECRET_KEY = os.getenv("JWT_SECRET_KEY", "change_me_generate_32_byte_hex_secret")
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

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
    ("/api/v1/menu/readyz", "menu-stock-service"),
    ("/api/v1/orders/readyz", "order-service"),
    ("/api/v1/bills/readyz", "billing-reports-service"),
    ("/ws/readyz", "realtime-gateway"),
]

EXPECTED_SPA_ROUTES: tuple[str, ...] = (
    "/",
    "/login",
    "/waiter",
    "/kds",
    "/qr/demo-token",
    "/cashier",
    "/manager",
)

_ASSET_PATH_RE = re.compile(r"""(?:src|href)=["'](/assets/[^"']+)["']""")


def extract_spa_asset_paths(html: str) -> list[str]:
    """Extract unique Vite `/assets/*` bundle paths referenced by `index.html`."""
    seen: set[str] = set()
    ordered: list[str] = []
    for match in _ASSET_PATH_RE.finditer(html):
        asset_path = match.group(1)
        if asset_path not in seen:
            seen.add(asset_path)
            ordered.append(asset_path)
    return ordered


def _tls13_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.maximum_version = ssl.TLSVersion.TLSv1_3
    return ctx


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def compute_ws_accept_key(ws_key: str) -> str:
    """Compute the RFC 6455 Sec-WebSocket-Accept header value for `ws_key`."""
    digest = hashlib.sha1((ws_key + WS_GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def encode_client_ws_frame(
    payload: bytes,
    *,
    opcode: int = 0x1,
    mask_key: bytes | None = None,
) -> bytes:
    """Encode a masked RFC 6455 client-to-server WebSocket frame."""
    key = mask_key if mask_key is not None else os.urandom(4)
    if len(key) != 4:
        raise ValueError("WebSocket mask key must be exactly 4 bytes.")

    length = len(payload)
    header = bytearray([0x80 | (opcode & 0x0F)])
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    header.extend(key)

    masked = bytes(byte ^ key[idx % 4] for idx, byte in enumerate(payload))
    return bytes(header) + masked


def decode_ws_frame(buffer: bytes) -> tuple[int, bytes, bytes]:
    """Decode one complete RFC 6455 WebSocket frame from `buffer`.

    Returns `(opcode, payload, remaining_bytes)` or raises `ValueError` if incomplete.
    """
    if len(buffer) < 2:
        raise ValueError("Incomplete WebSocket frame header.")

    opcode = buffer[0] & 0x0F
    masked = bool(buffer[1] & 0x80)
    length = buffer[1] & 0x7F
    offset = 2

    if length == 126:
        if len(buffer) < offset + 2:
            raise ValueError("Incomplete 16-bit WebSocket payload length.")
        length = struct.unpack("!H", buffer[offset : offset + 2])[0]
        offset += 2
    elif length == 127:
        if len(buffer) < offset + 8:
            raise ValueError("Incomplete 64-bit WebSocket payload length.")
        length = struct.unpack("!Q", buffer[offset : offset + 8])[0]
        offset += 8

    mask_key = b""
    if masked:
        if len(buffer) < offset + 4:
            raise ValueError("Incomplete WebSocket mask key.")
        mask_key = buffer[offset : offset + 4]
        offset += 4

    if len(buffer) < offset + length:
        raise ValueError("Incomplete WebSocket frame payload.")

    raw_payload = buffer[offset : offset + length]
    if masked:
        raw_payload = bytes(byte ^ mask_key[idx % 4] for idx, byte in enumerate(raw_payload))
    return opcode, raw_payload, buffer[offset + length :]


def _recv_ws_frame(sock: ssl.SSLSocket, pending: bytearray) -> tuple[int, bytes]:
    while True:
        try:
            opcode, payload, remainder = decode_ws_frame(bytes(pending))
            pending[:] = remainder
            return opcode, payload
        except ValueError:
            chunk = sock.recv(4096)
            if not chunk:
                raise AssertionError(
                    "WebSocket connection closed before frame completed."
                ) from None
            pending.extend(chunk)


def _make_hs256_ws_token(secret: str) -> tuple[str, str]:
    now = int(time.time())
    tenant_id = str(uuid4())
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "sub": str(uuid4()),
        "tenant_id": tenant_id,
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
    return f"{signing_input}.{_b64url(signature)}", tenant_id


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


def check_wss_upgrade_and_frames() -> None:
    ctx = _tls13_context()
    ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
    expected_accept = compute_ws_accept_key(ws_key)
    ws_token, expected_tenant_id = _make_hs256_ws_token(JWT_SECRET_KEY)
    raw_req = (
        f"GET /ws?token={ws_token}&channels=kds,tables HTTP/1.1\r\n"
        f"Host: {HOST}\r\n"
        f"Upgrade: websocket\r\n"
        f"Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {ws_key}\r\n"
        f"Sec-WebSocket-Version: 13\r\n\r\n"
    ).encode("ascii")

    with socket.create_connection((HOST, HTTPS_PORT), timeout=10) as sock:
        with ctx.wrap_socket(sock, server_hostname=HOST) as tls_sock:
            tls_sock.settimeout(10.0)
            tls_sock.sendall(raw_req)

            raw_buf = bytearray()
            while b"\r\n\r\n" not in raw_buf:
                chunk = tls_sock.recv(4096)
                if not chunk:
                    raise AssertionError("WSS handshake closed before HTTP headers completed.")
                raw_buf.extend(chunk)

            header_bytes, remainder = bytes(raw_buf).split(b"\r\n\r\n", 1)
            header_lines = header_bytes.decode("utf-8", errors="replace").split("\r\n")
            status_line = header_lines[0] if header_lines else ""
            assert "101" in status_line, (
                f"Expected HTTP 101 Switching Protocols, got: {status_line!r}"
            )
            headers = {
                k.strip().lower(): v.strip()
                for line in header_lines[1:]
                if ":" in line
                for k, v in [line.split(":", 1)]
            }
            assert headers.get("sec-websocket-accept") == expected_accept, (
                f"Sec-WebSocket-Accept mismatch: got {headers.get('sec-websocket-accept')!r}"
            )
            print(f"[PASS] {tls_sock.version()} WSS /ws upgrade succeeded ({status_line})")

            pending = bytearray(remainder)
            opcode, hello_payload = _recv_ws_frame(tls_sock, pending)
            assert opcode == 0x1, f"Expected text frame (0x1), got opcode={opcode}"
            hello = json.loads(hello_payload.decode("utf-8"))
            assert hello.get("type") == "connected", f"Unexpected hello frame: {hello!r}"
            assert hello.get("tenant_id") == expected_tenant_id
            assert hello.get("channels") == ["kds", "tables"]
            print(f"[PASS] WSS /ws initial connected frame received ({hello['channels']})")

            # Exchange multiple ping/pong frames separated by an idle pause (Day 09 keepalive check)
            for attempt in range(1, 3):
                if attempt > 1:
                    time.sleep(1.0)
                started = time.perf_counter()
                ping_frame = encode_client_ws_frame(b'{"type":"ping"}', opcode=0x1)
                tls_sock.sendall(ping_frame)
                pong_opcode, pong_payload = _recv_ws_frame(tls_sock, pending)
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                assert pong_opcode == 0x1, f"Expected pong text frame, got opcode={pong_opcode}"
                pong = json.loads(pong_payload.decode("utf-8"))
                assert pong.get("type") == "pong", f"Unexpected pong payload: {pong!r}"
                assert str(pong.get("timestamp", "")).endswith("Z")
                assert elapsed_ms < 1000.0, (
                    f"WSS ping/pong latency exceeded 1s NFR-1 budget: {elapsed_ms:.1f}ms"
                )
                print(
                    f"[PASS] WSS /ws keepalive ping/pong #{attempt} passed in {elapsed_ms:.1f} ms"
                )

            # Send clean RFC 6455 close frame (1000 Normal Closure)
            tls_sock.sendall(encode_client_ws_frame(struct.pack("!H", 1000), opcode=0x8))


def check_frontend_spa_and_single_origin() -> None:
    ctx = _tls13_context()
    root_html = ""
    for route in EXPECTED_SPA_ROUTES:
        conn = http.client.HTTPSConnection(HOST, HTTPS_PORT, context=ctx, timeout=5)
        conn.request("GET", route, headers={"Accept": "text/html"})
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", errors="replace")
        tls_ver = conn.sock.version() if conn.sock else "unknown"
        content_type = resp.getheader("Content-Type", "")
        cache_control = resp.getheader("Cache-Control", "")
        hsts = resp.getheader("Strict-Transport-Security", "")
        nosniff = resp.getheader("X-Content-Type-Options", "")
        conn.close()

        assert resp.status == 200, f"SPA {route}: expected 200, got {resp.status}"
        assert tls_ver == "TLSv1.3", f"SPA {route}: expected TLSv1.3, got {tls_ver}"
        assert "text/html" in content_type.lower(), (
            f"SPA {route}: expected text/html, got {content_type!r}"
        )
        assert '<div id="root"></div>' in body, f"SPA {route}: missing React root container"
        assert "no-cache" in cache_control.lower(), (
            f"SPA {route}: expected no-cache Cache-Control, got {cache_control!r}"
        )
        assert "max-age=31536000" in hsts, f"SPA {route}: missing HSTS header ({hsts!r})"
        assert nosniff.lower() == "nosniff", (
            f"SPA {route}: missing X-Content-Type-Options: nosniff ({nosniff!r})"
        )
        if route == "/":
            root_html = body
        print(f"[PASS] {tls_ver} [spa] GET {route} -> 200 HTML")

    asset_paths = extract_spa_asset_paths(root_html)
    assert asset_paths, "Expected at least one /assets/* bundle reference in served index.html"
    for asset_path in asset_paths:
        conn = http.client.HTTPSConnection(HOST, HTTPS_PORT, context=ctx, timeout=5)
        conn.request("GET", asset_path)
        resp = conn.getresponse()
        payload = resp.read()
        cache_control = resp.getheader("Cache-Control", "")
        nosniff = resp.getheader("X-Content-Type-Options", "")
        conn.close()
        assert resp.status == 200 and len(payload) > 0, (
            f"Asset {asset_path}: expected non-empty 200, got {resp.status}"
        )
        assert "immutable" in cache_control.lower(), (
            f"Asset {asset_path}: expected immutable cache header, got {cache_control!r}"
        )
        assert nosniff.lower() == "nosniff", (
            f"Asset {asset_path}: missing X-Content-Type-Options: nosniff"
        )
        print(f"[PASS] TLSv1.3 [asset] GET {asset_path} ({len(payload)} bytes, immutable)")

    # Unmatched /api/* path must return JSON 404, never SPA index.html
    conn = http.client.HTTPSConnection(HOST, HTTPS_PORT, context=ctx, timeout=5)
    conn.request("GET", "/api/v1/unmatched-route-probe")
    resp = conn.getresponse()
    body = resp.read().decode("utf-8", errors="replace")
    content_type = resp.getheader("Content-Type", "")
    conn.close()
    assert resp.status == 404, f"Expected 404 for unknown API route, got {resp.status}"
    assert "application/json" in content_type.lower(), (
        f"Expected JSON 404 for unknown API route, got {content_type!r}"
    )
    data = json.loads(body)
    assert data.get("gateway") == "nginx", f"Unexpected API 404 body: {data!r}"
    print("[PASS] TLSv1.3 [api-guard] GET /api/v1/unmatched-route-probe -> 404 JSON")


def main() -> int:
    check_http_redirect()
    check_tls12_rejected()
    _check_json_routes(EXPECTED_HEALTH_ROUTES, label="healthz")
    _check_json_routes(EXPECTED_READY_ROUTES, label="readyz")
    check_wss_upgrade_and_frames()
    check_frontend_spa_and_single_origin()
    print(
        "\nAll Day 14 Nginx TLS 1.3 + single-origin SPA + backend /healthz, /readyz "
        "& WSS frame checks passed."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
