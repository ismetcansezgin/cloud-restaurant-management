"""Day 14 live integration tests verifying single-origin Frontend SPA + API + WSS on Nginx TLS 1.3.

Verifies against the running Docker Compose stack behind `https://localhost`:
- All SPA routes (`/`, `/login`, `/waiter`, `/kds`, `/qr/:token`, `/cashier`, `/manager`)
  return `200 OK` HTML with `<div id="root"></div>`, `no-cache`, and HSTS/nosniff headers.
- Content-hashed Vite JS/CSS bundles under `/assets/*` are served with `immutable` cache headers.
- Unknown `/api/v1/*` paths return JSON `404` instead of SPA HTML fallback.
- Same-origin auth (`POST /api/v1/auth/login`, `GET /api/v1/auth/me`) and live WebSocket
  (`wss://localhost/ws` with `Origin: https://localhost`) succeed on the exact same origin.
"""

from __future__ import annotations

import asyncio
import json
import os
import ssl
from urllib.parse import urlparse

import httpx
import pytest
import websockets
from scripts.verify_nginx_routing import EXPECTED_SPA_ROUTES, extract_spa_asset_paths


def _build_tls13_ssl_context() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.maximum_version = ssl.TLSVersion.TLSv1_3
    return ctx


@pytest.mark.asyncio
async def test_day14_nginx_serves_spa_routes_assets_and_api_404_guard(
    live_tls_base_url: str,
) -> None:
    async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
        try:
            root_res = await client.get(f"{live_tls_base_url}/")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live Nginx gateway not reachable at {live_tls_base_url}: {exc}")

        assert root_res.status_code == 200
        assert "text/html" in root_res.headers.get("content-type", "").lower()
        assert '<div id="root"></div>' in root_res.text
        assert "no-cache" in root_res.headers.get("cache-control", "").lower()
        assert "max-age=31536000" in root_res.headers.get("strict-transport-security", "")
        assert root_res.headers.get("x-content-type-options", "").lower() == "nosniff"
        assert root_res.headers.get("x-frame-options", "").upper() == "SAMEORIGIN"

        # Every React Router SPA route must fall back to index.html cleanly
        for route in EXPECTED_SPA_ROUTES:
            res = await client.get(f"{live_tls_base_url}{route}", headers={"Accept": "text/html"})
            assert res.status_code == 200, f"SPA route {route} returned {res.status_code}"
            assert "text/html" in res.headers.get("content-type", "").lower()
            assert '<div id="root"></div>' in res.text
            assert "no-cache" in res.headers.get("cache-control", "").lower()

        # Built Vite assets must be served from the same origin with immutable caching
        asset_paths = extract_spa_asset_paths(root_res.text)
        assert asset_paths, "index.html did not reference any /assets/* Vite bundles"
        for asset_path in asset_paths:
            asset_res = await client.get(f"{live_tls_base_url}{asset_path}")
            assert asset_res.status_code == 200, (
                f"Asset {asset_path} returned {asset_res.status_code}"
            )
            assert len(asset_res.content) > 0
            assert "immutable" in asset_res.headers.get("cache-control", "").lower()
            assert asset_res.headers.get("x-content-type-options", "").lower() == "nosniff"

        # Unknown /api/* paths must return JSON 404 (never SPA HTML)
        missing_api = await client.get(f"{live_tls_base_url}/api/v1/day14-nonexistent-endpoint")
        assert missing_api.status_code == 404
        assert "application/json" in missing_api.headers.get("content-type", "").lower()
        assert missing_api.json().get("gateway") == "nginx"


@pytest.mark.asyncio
async def test_day14_single_origin_frontend_auth_and_wss_handshake(
    live_tls_base_url: str,
) -> None:
    parsed = urlparse(live_tls_base_url)
    if parsed.scheme != "https" or not parsed.netloc:
        pytest.skip(f"LIVE_TLS_BASE_URL must be HTTPS, got {live_tls_base_url!r}")

    origin = f"https://{parsed.netloc}"
    wss_base = f"wss://{parsed.netloc}"
    password = os.getenv("SEED_DEFAULT_PASSWORD", "DemoPass123!")

    async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
        try:
            login_page = await client.get(f"{origin}/login")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live Nginx gateway not reachable at {origin}: {exc}")
        assert login_page.status_code == 200
        assert '<div id="root"></div>' in login_page.text

        # Authenticate on the exact same origin as the SPA
        login_res = await client.post(
            f"{origin}/api/v1/auth/login",
            headers={"Origin": origin},
            json={
                "restaurant_slug": "bistro-demo",
                "email": "waiter@bistro.local",
                "password": password,
            },
        )
        assert login_res.status_code == 200, (
            f"Login failed: {login_res.status_code} {login_res.text}"
        )
        tokens = login_res.json()
        access_token = tokens["access_token"]

        me_res = await client.get(
            f"{origin}/api/v1/auth/me",
            headers={
                "Origin": origin,
                "Authorization": f"Bearer {access_token}",
            },
        )
        assert me_res.status_code == 200, f"/auth/me failed: {me_res.status_code} {me_res.text}"
        me_payload = me_res.json()
        assert me_payload["role"] == "waiter"
        assert me_payload["tenant_id"]

    # Open authenticated WSS on the exact same origin (wss://localhost/ws)
    ssl_ctx = _build_tls13_ssl_context()
    ws_url = f"{wss_base}/ws?token={access_token}&channels=kds,tables"
    async with websockets.connect(
        ws_url,
        ssl=ssl_ctx,
        additional_headers={"Origin": origin},
        open_timeout=10,
    ) as ws:
        hello = json.loads(await asyncio.wait_for(ws.recv(), timeout=5.0))
        assert hello["type"] == "connected"
        assert hello["tenant_id"] == me_payload["tenant_id"]
        assert set(hello["channels"]) == {"kds", "tables"}

        await ws.send(json.dumps({"type": "ping"}))
        pong = json.loads(await asyncio.wait_for(ws.recv(), timeout=5.0))
        assert pong["type"] == "pong"
        assert str(pong["timestamp"]).endswith("Z")
