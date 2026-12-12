"""Live integration tests verifying Nginx TLS 1.3 WSS proxy framing and keepalive (Day 09).

Exercises real `wss://localhost/ws` connections through Nginx to `realtime-gateway:8005`:
- Strict TLS 1.3 handshake (`NFR-5`) with live JWT from `auth-service`
- Bidirectional JSON frames (`connected`, multi-round `ping` -> `pong` across idle intervals
  without timeout drops) and RFC 6455 protocol-level ping/pong forwarding (`NFR-1`, `NFR-6`)
- `Authorization: Bearer` header forwarding and clean auth/RBAC rejection propagation
- Concurrent multi-client WSS sessions without head-of-line blocking or frame loss
"""

from __future__ import annotations

import asyncio
import json
import os
import ssl
import time
from urllib.parse import urlparse

import httpx
import pytest
import websockets
from websockets.exceptions import ConnectionClosed, InvalidStatus


def _build_strict_tls13_ssl_context() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.maximum_version = ssl.TLSVersion.TLSv1_3
    return ctx


def _to_wss_base_url(live_tls_base_url: str) -> str:
    parsed = urlparse(live_tls_base_url)
    if parsed.scheme != "https" or not parsed.netloc:
        pytest.skip(f"LIVE_TLS_BASE_URL must be HTTPS for WSS proxy tests, got {live_tls_base_url}")
    return f"wss://{parsed.netloc}"


async def _login_staff(
    client: httpx.AsyncClient,
    live_tls_base_url: str,
    *,
    tenant_slug: str,
    email: str,
) -> tuple[str, str]:
    password = os.getenv("SEED_DEFAULT_PASSWORD", "DemoPass123!")
    resp = await client.post(
        f"{live_tls_base_url}/api/v1/auth/login",
        json={"tenant_slug": tenant_slug, "email": email, "password": password},
    )
    assert resp.status_code == 200, f"Login failed for {email}: {resp.status_code} {resp.text}"
    body = resp.json()
    return str(body["access_token"]), str(body["user"]["tenant_id"])


@pytest.mark.asyncio
async def test_nginx_wss_tls13_sustained_keepalive_and_control_frames(
    live_tls_base_url: str,
) -> None:
    wss_base = _to_wss_base_url(live_tls_base_url)
    ssl_ctx = _build_strict_tls13_ssl_context()

    async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
        try:
            health = await client.get(f"{live_tls_base_url}/ws/healthz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live Nginx WSS gateway not reachable at {live_tls_base_url}: {exc}")
        assert health.status_code == 200

        token, tenant_id = await _login_staff(
            client,
            live_tls_base_url,
            tenant_slug="bistro-istanbul",
            email="waiter@bistro.local",
        )

    ws_url = f"{wss_base}/ws?token={token}&channels=kds,tables"
    async with websockets.connect(
        ws_url,
        ssl=ssl_ctx,
        open_timeout=10,
        ping_interval=None,
    ) as ws:
        ssl_obj = ws.transport.get_extra_info("ssl_object")
        assert ssl_obj is not None and ssl_obj.version() == "TLSv1.3"

        hello_raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
        hello = json.loads(hello_raw)
        assert hello == {
            "type": "connected",
            "tenant_id": tenant_id,
            "channels": ["kds", "tables"],
        }

        # Verify sustained bidirectional frames across idle pauses without timeout drops
        for round_idx in range(3):
            if round_idx > 0:
                await asyncio.sleep(1.5)
            started = time.perf_counter()
            await ws.send(json.dumps({"type": "ping"}))
            pong_raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            pong = json.loads(pong_raw)
            assert pong["type"] == "pong"
            assert pong["timestamp"].endswith("Z")
            assert elapsed_ms < 1000.0, f"WSS round-trip exceeded 1s NFR-1 target: {elapsed_ms:.1f}"

        # Verify RFC 6455 protocol-level ping/pong control frames traverse Nginx cleanly
        pong_waiter = await ws.ping(b"nginx-day09-keepalive")
        await asyncio.wait_for(pong_waiter, timeout=5.0)


@pytest.mark.asyncio
async def test_nginx_wss_forwards_auth_header_and_propagates_rejections(
    live_tls_base_url: str,
) -> None:
    wss_base = _to_wss_base_url(live_tls_base_url)
    ssl_ctx = _build_strict_tls13_ssl_context()

    async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
        try:
            await client.get(f"{live_tls_base_url}/ws/healthz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live Nginx WSS gateway not reachable at {live_tls_base_url}: {exc}")

        chef_token, tenant_id = await _login_staff(
            client,
            live_tls_base_url,
            tenant_slug="bistro-istanbul",
            email="chef@bistro.local",
        )

    # Valid Authorization: Bearer header forwarded through Nginx WSS proxy
    async with websockets.connect(
        f"{wss_base}/ws?channels=kds",
        ssl=ssl_ctx,
        additional_headers={"Authorization": f"Bearer {chef_token}"},
        open_timeout=10,
        ping_interval=None,
    ) as ws:
        hello = json.loads(await asyncio.wait_for(ws.recv(), timeout=5.0))
        assert hello == {
            "type": "connected",
            "tenant_id": tenant_id,
            "channels": ["kds"],
        }

    # Missing token must be rejected cleanly (not Nginx 502/504)
    with pytest.raises((InvalidStatus, ConnectionClosed)) as missing_exc:
        async with websockets.connect(f"{wss_base}/ws", ssl=ssl_ctx, open_timeout=10) as ws:
            await asyncio.wait_for(ws.recv(), timeout=5.0)
    if isinstance(missing_exc.value, InvalidStatus):
        assert missing_exc.value.response.status_code in (401, 403)
    else:
        assert missing_exc.value.rcvd is not None and missing_exc.value.rcvd.code == 4401

    # Chef requesting unauthorized 'tables' channel must be rejected cleanly
    with pytest.raises((InvalidStatus, ConnectionClosed)) as forbidden_exc:
        async with websockets.connect(
            f"{wss_base}/ws?token={chef_token}&channels=tables",
            ssl=ssl_ctx,
            open_timeout=10,
        ) as ws:
            await asyncio.wait_for(ws.recv(), timeout=5.0)
    if isinstance(forbidden_exc.value, InvalidStatus):
        assert forbidden_exc.value.response.status_code in (401, 403)
    else:
        assert forbidden_exc.value.rcvd is not None and forbidden_exc.value.rcvd.code == 4403


@pytest.mark.asyncio
async def test_nginx_wss_handles_concurrent_multi_client_sessions(
    live_tls_base_url: str,
) -> None:
    wss_base = _to_wss_base_url(live_tls_base_url)
    ssl_ctx = _build_strict_tls13_ssl_context()

    async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
        try:
            await client.get(f"{live_tls_base_url}/ws/healthz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live Nginx WSS gateway not reachable at {live_tls_base_url}: {exc}")

        waiter_token, tenant_id = await _login_staff(
            client,
            live_tls_base_url,
            tenant_slug="bistro-istanbul",
            email="waiter@bistro.local",
        )
        chef_token, _ = await _login_staff(
            client,
            live_tls_base_url,
            tenant_slug="bistro-istanbul",
            email="chef@bistro.local",
        )

    async with (
        websockets.connect(
            f"{wss_base}/ws?token={waiter_token}&channels=tables,kds",
            ssl=ssl_ctx,
            open_timeout=10,
            ping_interval=None,
        ) as waiter_ws,
        websockets.connect(
            f"{wss_base}/ws?token={chef_token}&channels=kds",
            ssl=ssl_ctx,
            open_timeout=10,
            ping_interval=None,
        ) as chef_ws,
    ):
        waiter_hello, chef_hello = await asyncio.gather(
            asyncio.wait_for(waiter_ws.recv(), timeout=5.0),
            asyncio.wait_for(chef_ws.recv(), timeout=5.0),
        )
        assert json.loads(waiter_hello) == {
            "type": "connected",
            "tenant_id": tenant_id,
            "channels": ["tables", "kds"],
        }
        assert json.loads(chef_hello) == {
            "type": "connected",
            "tenant_id": tenant_id,
            "channels": ["kds"],
        }

        await asyncio.gather(
            waiter_ws.send(json.dumps({"type": "ping"})),
            chef_ws.send(json.dumps({"type": "ping"})),
        )
        waiter_pong, chef_pong = await asyncio.gather(
            asyncio.wait_for(waiter_ws.recv(), timeout=5.0),
            asyncio.wait_for(chef_ws.recv(), timeout=5.0),
        )
        assert json.loads(waiter_pong)["type"] == "pong"
        assert json.loads(chef_pong)["type"] == "pong"
