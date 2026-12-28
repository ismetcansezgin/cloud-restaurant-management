"""Day 25 live integration test verifying Ingress TLS 1.3 via `openssl s_client -tls1_3` (NFR-5).

Targets `K8S_INGRESS_BASE_URL` when set (Kind/Minikube Ingress), otherwise falls back to
`LIVE_TLS_BASE_URL` (CI Docker Compose Nginx TLS 1.3 gateway). Skips cleanly when unreachable.
"""

from __future__ import annotations

import os
import ssl
from urllib.parse import urlparse

import httpx
import pytest
from scripts.verify_ingress_tls13 import (
    RFC8446_TLS13_CIPHERS,
    find_openssl_binary,
    verify_openssl_tls12_rejected,
    verify_openssl_tls13,
    verify_python_ssl_tls13,
)


def _strict_tls13_context() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.maximum_version = ssl.TLSVersion.TLSv1_3
    return ctx


@pytest.mark.asyncio
async def test_live_ingress_openssl_tls13_and_hsts_header(live_tls_base_url: str) -> None:
    """Confirm live Ingress/gateway negotiates strict TLS 1.3, rejects TLS 1.2, and emits HSTS."""
    target_url = (os.getenv("K8S_INGRESS_BASE_URL") or live_tls_base_url).rstrip("/")
    parsed = urlparse(target_url)
    if parsed.scheme != "https" or not parsed.hostname:
        pytest.skip(f"Target TLS URL must be HTTPS, got {target_url!r}")

    host = parsed.hostname
    port = parsed.port or 443

    async with httpx.AsyncClient(verify=_strict_tls13_context(), timeout=10.0) as client:
        try:
            resp = await client.get(f"{target_url}/healthz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live TLS endpoint unreachable at {target_url}: {exc}")
        assert resp.status_code == 200
        hsts = (resp.headers.get("strict-transport-security") or "").lower()
        assert "max-age=31536000" in hsts
        assert "includesubdomains" in hsts

    py_check = verify_python_ssl_tls13(host, port, sni=host, timeout_seconds=10.0)
    assert py_check.protocol == "TLSv1.3"
    assert py_check.cipher in RFC8446_TLS13_CIPHERS
    assert py_check.tls12_rejected is True

    openssl_bin = find_openssl_binary()
    if openssl_bin is None:
        pytest.skip("OpenSSL binary not installed for live s_client check.")

    handshake = verify_openssl_tls13(
        host,
        port,
        sni=host,
        openssl_bin=openssl_bin,
        timeout_seconds=10.0,
    )
    assert handshake.protocol == "TLSv1.3"
    assert handshake.cipher in RFC8446_TLS13_CIPHERS

    rejection = verify_openssl_tls12_rejected(
        host,
        port,
        sni=host,
        openssl_bin=openssl_bin,
        timeout_seconds=10.0,
    )
    assert rejection.rejected is True, rejection.raw_output
