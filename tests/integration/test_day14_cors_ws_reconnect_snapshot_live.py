"""Live stack integration tests for Day 14: CORS, WS reconnect edge cases, and snapshot resync.

Runs against the full Docker Compose stack behind Nginx TLS 1.3 (`LIVE_TLS_BASE_URL=https://localhost`)
and Redis (`REDIS_URL=redis://127.0.0.1:6379/0`). Skips cleanly in unit-only environments.
"""

from __future__ import annotations

import asyncio
import json
import os
import ssl
import time
from urllib.parse import urlparse
from uuid import uuid4

import httpx
import pytest
import websockets
from websockets.exceptions import ConnectionClosed, InvalidStatus

from shared.cors import CORS_EXPOSE_HEADERS


def _strict_tls13_context() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.maximum_version = ssl.TLSVersion.TLSv1_3
    return ctx


def _to_wss_base_url(live_tls_base_url: str) -> str:
    parsed = urlparse(live_tls_base_url)
    if parsed.scheme != "https" or not parsed.netloc:
        pytest.skip(f"LIVE_TLS_BASE_URL must be HTTPS, got {live_tls_base_url!r}")
    return f"wss://{parsed.netloc}"


async def _login_actor(
    client: httpx.AsyncClient,
    base_url: str,
    *,
    tenant_slug: str,
    email: str,
) -> tuple[str, str]:
    password = os.getenv("SEED_DEFAULT_PASSWORD", "DemoPass123!")
    resp = await client.post(
        f"{base_url}/api/v1/auth/login",
        json={"tenant_slug": tenant_slug, "email": email, "password": password},
    )
    assert resp.status_code == 200, f"Login failed for {email}: {resp.status_code} {resp.text}"
    body = resp.json()
    return str(body["access_token"]), str(body["user"]["tenant_id"])


@pytest.mark.asyncio
async def test_live_tls_cors_preflight_and_headers_all_services(live_tls_base_url: str) -> None:
    tls_ctx = _strict_tls13_context()
    endpoints = (
        "/api/v1/auth/healthz",
        "/api/v1/menu/healthz",
        "/api/v1/orders/healthz",
        "/api/v1/bills/healthz",
        "/ws/healthz",
    )

    async with httpx.AsyncClient(verify=tls_ctx, timeout=10.0) as client:
        for path in endpoints:
            preflight = await client.options(
                f"{live_tls_base_url}{path}",
                headers={
                    "Origin": "http://localhost:5173",
                    "Access-Control-Request-Method": "POST",
                    "Access-Control-Request-Headers": "Authorization,Idempotency-Key,Content-Type",
                },
            )
            assert preflight.status_code == 200, f"{path}: {preflight.status_code}"
            assert preflight.headers.get("access-control-allow-origin") == "http://localhost:5173"
            assert preflight.headers.get("access-control-allow-credentials") == "true"

            res = await client.get(
                f"{live_tls_base_url}{path}",
                headers={"Origin": "https://localhost"},
            )
            assert res.status_code == 200
            assert res.headers.get("access-control-allow-origin") == "https://localhost"
            exposed = {
                h.strip().lower()
                for h in res.headers.get("access-control-expose-headers", "").split(",")
                if h.strip()
            }
            for expected_header in CORS_EXPOSE_HEADERS:
                assert expected_header.lower() in exposed

            disallowed = await client.options(
                f"{live_tls_base_url}{path}",
                headers={
                    "Origin": "https://evil.example",
                    "Access-Control-Request-Method": "GET",
                },
            )
            assert "access-control-allow-origin" not in disallowed.headers


@pytest.mark.asyncio
async def test_live_snapshot_resync_lifecycle_rbac_and_tenant_isolation(
    live_tls_base_url: str,
) -> None:
    tls_ctx = _strict_tls13_context()
    async with httpx.AsyncClient(verify=tls_ctx, timeout=15.0) as client:
        waiter_tok, tenant_a = await _login_actor(
            client,
            live_tls_base_url,
            tenant_slug="bistro-istanbul",
            email="waiter@bistro-istanbul.demo",
        )
        chef_tok, _ = await _login_actor(
            client,
            live_tls_base_url,
            tenant_slug="bistro-istanbul",
            email="chef@bistro-istanbul.demo",
        )
        cashier_tok, _ = await _login_actor(
            client,
            live_tls_base_url,
            tenant_slug="bistro-istanbul",
            email="cashier@bistro-istanbul.demo",
        )
        mgr_b_tok, tenant_b = await _login_actor(
            client,
            live_tls_base_url,
            tenant_slug="anatolian-grill",
            email="manager@anatolian-grill.demo",
        )

        # Chef is forbidden from requesting tables channel in snapshot
        chef_forbidden = await client.get(
            f"{live_tls_base_url}/api/v1/orders/snapshot?channels=tables",
            headers={"Authorization": f"Bearer {chef_tok}"},
        )
        assert chef_forbidden.status_code == 403

        # Pick an empty table and available menu item from initial Waiter snapshot
        init_res = await client.get(
            f"{live_tls_base_url}/api/v1/orders/snapshot",
            headers={"Authorization": f"Bearer {waiter_tok}"},
        )
        assert init_res.status_code == 200
        init_body = init_res.json()
        assert init_body["tenant_id"] == tenant_a
        assert init_body["kds_orders"] == []

        target_table = next(
            (
                t
                for t in init_body["tables"]
                if t["status"] == "empty" and t["active_order_count"] == 0
            ),
            None,
        )
        target_item = next(
            (m for m in init_body["menu_items"] if not m["is_sold_out"] and m["stock_qty"] >= 2),
            None,
        )
        assert target_table is not None, "Need an empty table for Day 14 snapshot test"
        assert target_item is not None, "Need an in-stock menu item for Day 14 snapshot test"
        table_id = target_table["id"]
        item_id = target_item["id"]

        # Create Waiter order -> Chef snapshot sees pending KDS order, Waiter sees unready count
        create_res = await client.post(
            f"{live_tls_base_url}/api/v1/orders",
            json={"table_id": table_id, "items": [{"menu_item_id": item_id, "quantity": 1}]},
            headers={
                "Authorization": f"Bearer {waiter_tok}",
                "Idempotency-Key": str(uuid4()),
            },
        )
        assert create_res.status_code == 201
        order_id = create_res.json()["order_id"]

        chef_snap = await client.get(
            f"{live_tls_base_url}/api/v1/orders/snapshot",
            headers={"Authorization": f"Bearer {chef_tok}"},
        )
        assert chef_snap.status_code == 200
        assert any(o["order_id"] == order_id for o in chef_snap.json()["kds_orders"])

        # Tenant B snapshot stays isolated from Tenant A order/table
        b_snap = await client.get(
            f"{live_tls_base_url}/api/v1/orders/snapshot",
            headers={"Authorization": f"Bearer {mgr_b_tok}"},
        )
        assert b_snap.status_code == 200
        assert b_snap.json()["tenant_id"] == tenant_b
        assert not any(o["order_id"] == order_id for o in b_snap.json()["kds_orders"])
        assert not any(t["id"] == table_id for t in b_snap.json()["tables"])

        # Chef marks ready -> Waiter/Cashier snapshots move order to ready_orders
        ready_res = await client.patch(
            f"{live_tls_base_url}/api/v1/orders/{order_id}/ready",
            headers={"Authorization": f"Bearer {chef_tok}"},
        )
        assert ready_res.status_code == 200

        cashier_snap = await client.get(
            f"{live_tls_base_url}/api/v1/orders/snapshot",
            headers={"Authorization": f"Bearer {cashier_tok}"},
        )
        assert cashier_snap.status_code == 200
        cashier_body = cashier_snap.json()
        assert cashier_body["menu_items"] == []
        assert cashier_body["kds_orders"] == []
        assert any(o["order_id"] == order_id for o in cashier_body["ready_orders"])
        snap_table = next(t for t in cashier_body["tables"] if t["id"] == table_id)
        assert snap_table["ready_order_count"] >= 1

        # Cashier closes bill -> snapshot cleans up table back to empty/zero active orders
        close_res = await client.post(
            f"{live_tls_base_url}/api/v1/bills/close",
            json={"table_id": table_id, "payment_method": "card"},
            headers={"Authorization": f"Bearer {cashier_tok}"},
        )
        assert close_res.status_code == 200

        post_close_snap = await client.get(
            f"{live_tls_base_url}/api/v1/orders/snapshot?channels=tables",
            headers={"Authorization": f"Bearer {waiter_tok}"},
        )
        assert post_close_snap.status_code == 200
        cleaned_table = next(t for t in post_close_snap.json()["tables"] if t["id"] == table_id)
        assert cleaned_table["status"] == "empty"
        assert cleaned_table["active_order_count"] == 0


@pytest.mark.asyncio
async def test_live_wss_origin_client_id_superseding_and_logout_ping_revocation(
    live_tls_base_url: str,
) -> None:
    tls_ctx = _strict_tls13_context()
    wss_base = _to_wss_base_url(live_tls_base_url)

    async with httpx.AsyncClient(verify=tls_ctx, timeout=15.0) as client:
        waiter_tok, tenant_a = await _login_actor(
            client,
            live_tls_base_url,
            tenant_slug="bistro-istanbul",
            email="waiter@bistro-istanbul.demo",
        )

        # 1. Foreign Origin is rejected with 4403
        with pytest.raises((ConnectionClosed, InvalidStatus)):
            async with websockets.connect(
                f"{wss_base}/ws?token={waiter_tok}&channels=tables",
                ssl=tls_ctx,
                origin="https://evil.example",  # type: ignore[arg-type]
                open_timeout=10,
                ping_interval=None,
            ) as bad_ws:
                await bad_ws.recv()

        # 2. Same client_id supersedes prior socket cleanly while sibling tab remains open
        ws_old = await websockets.connect(
            f"{wss_base}/ws?token={waiter_tok}&channels=tables&client_id=day14-tab-1",
            ssl=tls_ctx,
            origin="https://localhost",  # type: ignore[arg-type]
            open_timeout=10,
            ping_interval=None,
        )
        ws_sibling = await websockets.connect(
            f"{wss_base}/ws?token={waiter_tok}&channels=tables&client_id=day14-tab-2",
            ssl=tls_ctx,
            origin="https://localhost",  # type: ignore[arg-type]
            open_timeout=10,
            ping_interval=None,
        )
        try:
            hello_old = json.loads(await asyncio.wait_for(ws_old.recv(), timeout=5.0))
            hello_sib = json.loads(await asyncio.wait_for(ws_sibling.recv(), timeout=5.0))
            assert hello_old["type"] == "connected" and hello_old["tenant_id"] == tenant_a
            assert hello_sib["type"] == "connected" and hello_sib["tenant_id"] == tenant_a

            ws_new = await websockets.connect(
                f"{wss_base}/ws?token={waiter_tok}&channels=tables&client_id=day14-tab-1",
                ssl=tls_ctx,
                origin="https://localhost",  # type: ignore[arg-type]
                open_timeout=10,
                ping_interval=None,
            )
            try:
                hello_new = json.loads(await asyncio.wait_for(ws_new.recv(), timeout=5.0))
                assert hello_new["type"] == "connected"

                with pytest.raises(ConnectionClosed) as old_closed:
                    await asyncio.wait_for(ws_old.recv(), timeout=5.0)
                assert old_closed.value.code == 1000

                # Sibling tab still works (pong on ping)
                await ws_sibling.send(json.dumps({"type": "ping"}))
                pong_msg = json.loads(await asyncio.wait_for(ws_sibling.recv(), timeout=5.0))
                assert pong_msg["type"] == "pong"

                # 3. Logout revokes JWT JTI -> active sockets close with 4401 on next ping
                logout_res = await client.post(
                    f"{live_tls_base_url}/api/v1/auth/logout",
                    headers={"Authorization": f"Bearer {waiter_tok}"},
                )
                assert logout_res.status_code == 200

                await ws_new.send(json.dumps({"type": "ping"}))
                with pytest.raises(ConnectionClosed) as revoked_close:
                    deadline = time.perf_counter() + 5.0
                    while time.perf_counter() < deadline:
                        await asyncio.wait_for(ws_new.recv(), timeout=1.0)
                assert revoked_close.value.code == 4401
            finally:
                await ws_new.close()
        finally:
            await ws_old.close()
            await ws_sibling.close()
