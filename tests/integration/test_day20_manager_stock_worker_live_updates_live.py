"""Day 20 live integration tests: stock-worker deductions -> Manager WS & UI live updates.

Exercises the live Docker Compose stack behind Nginx TLS 1.3 (`https://localhost`):
1. Live TLS 1.3 + WSS test:
   - Manager creates a temporary menu item (`stock_qty = 5`).
   - Waiter places order for `3` -> `stock-worker` consumes job and publishes `stock_updated`
     (`stock_qty = 2`, `is_sold_out = False`) received live by Bistro Manager WSS; isolated
     from Aegean Manager and Bistro Chef WSS.
   - Waiter places order for remaining `2` -> `stock-worker` emits `stock_updated`
     (`stock_qty = 0`, `is_sold_out = True`).
2. Live headless Chromium CDP test on `/manager`:
   - Manager creates a temporary menu item (`stock_qty = 4`) and opens `/manager`.
   - Waiter places order for `2` -> Manager UI card updates live without reload to
     `data-stock-qty="2"` showing `"Low Stock (2)"`.
   - Waiter places order for `2` -> Manager UI card updates live without reload to
     `data-stock-qty="0"` showing `"Sold Out"`.
"""

from __future__ import annotations

import asyncio
import json
import os
import ssl
import tempfile
import time
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

import httpx
import pytest
import websockets
from scripts.verify_viewport_css import (
    _CdpClient,
    _pick_free_port,
    _wait_for_cdp_page_ws_url,
    _wait_for_selector,
    find_chromium_binary,
)

DEFAULT_DEMO_PASSWORD = "DemoPass123!"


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


async def _login(
    client: httpx.AsyncClient,
    base_url: str,
    tenant_slug: str,
    email: str,
    sessions_to_logout: list[tuple[str, str]],
) -> dict[str, Any]:
    password = os.getenv("SEED_DEFAULT_PASSWORD", DEFAULT_DEMO_PASSWORD)
    resp = await client.post(
        f"{base_url}/api/v1/auth/login",
        json={"tenant_slug": tenant_slug, "email": email, "password": password},
    )
    assert resp.status_code == 200, f"Login failed for {email}: {resp.status_code} {resp.text}"
    body = dict(resp.json())
    sessions_to_logout.append((body["access_token"], body["refresh_token"]))
    return body


async def _pick_empty_table(
    client: httpx.AsyncClient,
    base_url: str,
    waiter_tok: str,
) -> dict[str, Any]:
    snap = (
        await client.get(
            f"{base_url}/api/v1/orders/snapshot?channels=tables",
            headers={"Authorization": f"Bearer {waiter_tok}"},
        )
    ).json()
    table = next(
        (t for t in snap["tables"] if t["status"] == "empty" and t["active_order_count"] == 0),
        None,
    )
    assert table is not None, "Expected an empty Bistro table for Day 20 live test"
    return table


async def _cleanup(
    client: httpx.AsyncClient,
    base_url: str,
    *,
    table_id: str | None,
    order_ids: list[str],
    item_id: str | None,
    mgr_tok: str,
    waiter_tok: str,
    chef_tok: str,
    cashier_tok: str,
    sessions_to_logout: list[tuple[str, str]],
) -> None:
    for oid in order_ids:
        try:
            cancel_res = await client.patch(
                f"{base_url}/api/v1/orders/{oid}/cancel",
                headers={"Authorization": f"Bearer {waiter_tok}"},
                json={"reason": "Day 20 stock-worker live test cleanup"},
            )
            if cancel_res.status_code != 200:
                await client.patch(
                    f"{base_url}/api/v1/orders/{oid}/ready",
                    headers={"Authorization": f"Bearer {chef_tok}"},
                )
        except httpx.HTTPError:
            pass
    if table_id is not None:
        try:
            await client.post(
                f"{base_url}/api/v1/bills/close",
                headers={"Authorization": f"Bearer {cashier_tok}"},
                json={"table_id": table_id, "payment_method": "cash"},
            )
        except httpx.HTTPError:
            pass
    if item_id is not None:
        try:
            await client.patch(
                f"{base_url}/api/v1/menu/{item_id}",
                headers={"Authorization": f"Bearer {mgr_tok}"},
                json={"is_available": False},
            )
            await client.patch(
                f"{base_url}/api/v1/menu/{item_id}/stock",
                headers={"Authorization": f"Bearer {mgr_tok}"},
                json={"stock_qty": 0},
            )
        except httpx.HTTPError:
            pass
    for access_tok, refresh_tok in sessions_to_logout:
        try:
            await client.post(
                f"{base_url}/api/v1/auth/logout",
                headers={"Authorization": f"Bearer {access_tok}"},
                json={"refresh_token": refresh_tok},
            )
        except httpx.HTTPError:
            pass


async def _recv_stock_event(
    ws: Any,
    *,
    menu_item_id: str,
    expected_stock: int,
    expected_sold_out: bool,
    timeout_seconds: float = 6.0,
) -> dict[str, Any]:
    deadline = time.perf_counter() + timeout_seconds
    while True:
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            raise AssertionError(
                f"Timed out after {timeout_seconds:.1f}s waiting for stock_updated "
                f"({menu_item_id}: stock_qty={expected_stock}, is_sold_out={expected_sold_out})"
            )
        frame = json.loads(await asyncio.wait_for(ws.recv(), timeout=remaining))
        if (
            frame.get("event") == "stock_updated"
            and frame.get("menu_item_id") == menu_item_id
            and frame.get("stock_qty") == expected_stock
            and frame.get("is_sold_out") is expected_sold_out
        ):
            return frame


async def _drain_events_until_pong(ws: Any, timeout_seconds: float = 3.0) -> list[dict[str, Any]]:
    await ws.send(json.dumps({"type": "ping"}))
    events: list[dict[str, Any]] = []
    deadline = time.perf_counter() + timeout_seconds
    while True:
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            raise AssertionError("Timed out waiting for WSS pong frame")
        frame = json.loads(await asyncio.wait_for(ws.recv(), timeout=remaining))
        if frame.get("type") == "pong":
            return events
        events.append(frame)


@pytest.mark.asyncio
async def test_live_day20_manager_ws_receives_stock_worker_deductions_and_sellout(
    live_tls_base_url: str,
) -> None:
    """Bistro Manager WSS receives live `stock_updated` (5 -> 2 -> 0) from stock-worker."""
    tls_ctx = _strict_tls13_context()
    base = live_tls_base_url.rstrip("/")
    wss_base = _to_wss_base_url(base)
    sessions_to_logout: list[tuple[str, str]] = []
    order_ids: list[str] = []
    created_item_id: str | None = None
    table_id: str | None = None

    async with httpx.AsyncClient(verify=tls_ctx, timeout=15.0) as client:
        try:
            ready = await client.get(f"{base}/api/v1/menu/readyz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live TLS stack unreachable at {base}: {exc}")
        if ready.status_code != 200:
            pytest.skip("Live menu-stock-service is not ready.")

        mgr_s = await _login(
            client, base, "bistro-istanbul", "manager@bistro.local", sessions_to_logout
        )
        waiter_s = await _login(
            client, base, "bistro-istanbul", "waiter@bistro.local", sessions_to_logout
        )
        chef_s = await _login(
            client, base, "bistro-istanbul", "chef@bistro.local", sessions_to_logout
        )
        cashier_s = await _login(
            client, base, "bistro-istanbul", "cashier@bistro.local", sessions_to_logout
        )
        aegean_mgr_s = await _login(
            client, base, "aegean-kitchen", "manager@aegean.local", sessions_to_logout
        )

        mgr_tok = mgr_s["access_token"]
        waiter_tok = waiter_s["access_token"]
        chef_tok = chef_s["access_token"]
        cashier_tok = cashier_s["access_token"]
        aegean_tok = aegean_mgr_s["access_token"]

        try:
            table = await _pick_empty_table(client, base, waiter_tok)
            table_id = table["id"]

            item_res = await client.post(
                f"{base}/api/v1/menu",
                headers={"Authorization": f"Bearer {mgr_tok}"},
                json={
                    "name": f"Day20 Worker Probe {uuid4().hex[:6]}",
                    "category": "Main Course",
                    "description": "Temporary item for stock-worker live test",
                    "price": "145.00",
                    "stock_qty": 5,
                    "is_available": True,
                },
            )
            assert item_res.status_code == 201, item_res.text
            created_item_id = item_res.json()["id"]

            ws_mgr = await websockets.connect(
                f"{wss_base}/ws?token={mgr_tok}&channels=tables,kds",
                ssl=tls_ctx,
                origin="https://localhost",  # type: ignore[arg-type]
                open_timeout=10,
                ping_interval=None,
            )
            ws_aegean = await websockets.connect(
                f"{wss_base}/ws?token={aegean_tok}&channels=tables,kds",
                ssl=tls_ctx,
                origin="https://localhost",  # type: ignore[arg-type]
                open_timeout=10,
                ping_interval=None,
            )
            ws_chef = await websockets.connect(
                f"{wss_base}/ws?token={chef_tok}&channels=kds",
                ssl=tls_ctx,
                origin="https://localhost",  # type: ignore[arg-type]
                open_timeout=10,
                ping_interval=None,
            )
            try:
                for ws in (ws_mgr, ws_aegean, ws_chef):
                    hello = json.loads(await asyncio.wait_for(ws.recv(), timeout=5.0))
                    assert hello["type"] == "connected"

                # Order 1: deduct 3 units (5 -> 2)
                o1 = await client.post(
                    f"{base}/api/v1/orders",
                    headers={
                        "Authorization": f"Bearer {waiter_tok}",
                        "Idempotency-Key": str(uuid4()),
                    },
                    json={
                        "table_id": table_id,
                        "items": [{"menu_item_id": created_item_id, "quantity": 3}],
                    },
                )
                assert o1.status_code == 201, o1.text
                order_ids.append(o1.json()["order_id"])

                ev1 = await _recv_stock_event(
                    ws_mgr,
                    menu_item_id=created_item_id,
                    expected_stock=2,
                    expected_sold_out=False,
                    timeout_seconds=6.0,
                )
                assert ev1["tenant_id"] == mgr_s["user"]["tenant_id"]

                # Order 2: deduct remaining 2 units (2 -> 0, sold out)
                o2 = await client.post(
                    f"{base}/api/v1/orders",
                    headers={
                        "Authorization": f"Bearer {waiter_tok}",
                        "Idempotency-Key": str(uuid4()),
                    },
                    json={
                        "table_id": table_id,
                        "items": [{"menu_item_id": created_item_id, "quantity": 2}],
                    },
                )
                assert o2.status_code == 201, o2.text
                order_ids.append(o2.json()["order_id"])

                ev2 = await _recv_stock_event(
                    ws_mgr,
                    menu_item_id=created_item_id,
                    expected_stock=0,
                    expected_sold_out=True,
                    timeout_seconds=6.0,
                )
                assert ev2["tenant_id"] == mgr_s["user"]["tenant_id"]

                menu_list = (
                    await client.get(
                        f"{base}/api/v1/menu",
                        headers={"Authorization": f"Bearer {mgr_tok}"},
                    )
                ).json()["items"]
                persisted = next(i for i in menu_list if i["id"] == created_item_id)
                assert persisted["stock_qty"] == 0
                assert persisted["is_sold_out"] is True

                aegean_events = await _drain_events_until_pong(ws_aegean)
                chef_events = await _drain_events_until_pong(ws_chef)
                assert all(e.get("event") != "stock_updated" for e in aegean_events)
                assert all(e.get("event") != "stock_updated" for e in chef_events)
            finally:
                await asyncio.gather(ws_mgr.close(), ws_aegean.close(), ws_chef.close())
        finally:
            await _cleanup(
                client,
                base,
                table_id=table_id,
                order_ids=order_ids,
                item_id=created_item_id,
                mgr_tok=mgr_tok,
                waiter_tok=waiter_tok,
                chef_tok=chef_tok,
                cashier_tok=cashier_tok,
                sessions_to_logout=sessions_to_logout,
            )


@pytest.mark.asyncio
async def test_live_day20_manager_ui_displays_live_stock_worker_deductions_cdp(
    live_tls_base_url: str,
) -> None:
    """Headless Chromium `/manager` reflects stock-worker deductions (4 -> 2 -> 0) live."""
    binary = find_chromium_binary()
    if binary is None:
        pytest.skip("No headless Chrome/Chromium binary installed for Day 20 CDP test.")

    tls_ctx = _strict_tls13_context()
    base = live_tls_base_url.rstrip("/")
    sessions_to_logout: list[tuple[str, str]] = []
    order_ids: list[str] = []
    created_item_id: str | None = None
    table_id: str | None = None

    async with httpx.AsyncClient(verify=tls_ctx, timeout=15.0) as client:
        try:
            ready = await client.get(f"{base}/api/v1/menu/readyz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live TLS stack unreachable at {base}: {exc}")
        if ready.status_code != 200:
            pytest.skip("Live menu-stock-service is not ready.")

        mgr_s = await _login(
            client, base, "bistro-istanbul", "manager@bistro.local", sessions_to_logout
        )
        waiter_s = await _login(
            client, base, "bistro-istanbul", "waiter@bistro.local", sessions_to_logout
        )
        chef_s = await _login(
            client, base, "bistro-istanbul", "chef@bistro.local", sessions_to_logout
        )
        cashier_s = await _login(
            client, base, "bistro-istanbul", "cashier@bistro.local", sessions_to_logout
        )

        mgr_tok = mgr_s["access_token"]
        waiter_tok = waiter_s["access_token"]
        chef_tok = chef_s["access_token"]
        cashier_tok = cashier_s["access_token"]

        try:
            table = await _pick_empty_table(client, base, waiter_tok)
            table_id = table["id"]

            item_res = await client.post(
                f"{base}/api/v1/menu",
                headers={"Authorization": f"Bearer {mgr_tok}"},
                json={
                    "name": f"Day20 UI Probe {uuid4().hex[:6]}",
                    "category": "Main Course",
                    "description": "Temporary item for Manager live stock UI CDP test",
                    "price": "160.00",
                    "stock_qty": 4,
                    "is_available": True,
                },
            )
            assert item_res.status_code == 201, item_res.text
            created_item_id = item_res.json()["id"]

            port = _pick_free_port()
            with tempfile.TemporaryDirectory(
                prefix="crm-day20-manager-stock-cdp-",
                ignore_cleanup_errors=True,
            ) as profile_dir:
                proc = await asyncio.create_subprocess_exec(
                    binary,
                    "--headless=new",
                    "--disable-gpu",
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--ignore-certificate-errors",
                    "--mute-audio",
                    "--no-first-run",
                    "--no-default-browser-check",
                    f"--remote-debugging-port={port}",
                    f"--user-data-dir={profile_dir}",
                    "about:blank",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                try:
                    ws_url = await _wait_for_cdp_page_ws_url(port, timeout_seconds=25.0)
                    async with websockets.connect(ws_url, max_size=4 * 1024 * 1024) as raw_ws:
                        cdp = _CdpClient(raw_ws)
                        await cdp.send("Page.enable")
                        await cdp.send("Runtime.enable")
                        await cdp.send(
                            "Emulation.setDeviceMetricsOverride",
                            {
                                "width": 1280,
                                "height": 800,
                                "deviceScaleFactor": 1.0,
                                "mobile": False,
                            },
                        )

                        await cdp.send("Page.navigate", {"url": f"{base}/login"})
                        await _wait_for_selector(cdp, "form")
                        await cdp.evaluate(
                            f"""
                            (() => {{
                              window.localStorage.setItem(
                                'crm_access_token',
                                {json.dumps(mgr_s["access_token"])}
                              );
                              window.localStorage.setItem(
                                'crm_refresh_token',
                                {json.dumps(mgr_s["refresh_token"])}
                              );
                              window.localStorage.setItem(
                                'crm_user',
                                {json.dumps(json.dumps(mgr_s["user"]))}
                              );
                              return true;
                            }})()
                            """
                        )

                        await cdp.send("Page.navigate", {"url": f"{base}/manager"})
                        await _wait_for_selector(
                            cdp,
                            '[data-testid="ws-connection-badge"][data-ws-status="connected"]',
                            timeout_seconds=12.0,
                        )
                        sel_4 = (
                            f'article[data-menu-item-id="{created_item_id}"]'
                            '[data-stock-qty="4"]'
                        )
                        await _wait_for_selector(cdp, sel_4, timeout_seconds=12.0)

                        # Order 1: deduct 2 units (4 -> 2, Low Stock badge)
                        o1 = await client.post(
                            f"{base}/api/v1/orders",
                            headers={
                                "Authorization": f"Bearer {waiter_tok}",
                                "Idempotency-Key": str(uuid4()),
                            },
                            json={
                                "table_id": table_id,
                                "items": [{"menu_item_id": created_item_id, "quantity": 2}],
                            },
                        )
                        assert o1.status_code == 201, o1.text
                        order_ids.append(o1.json()["order_id"])

                        sel_2 = (
                            f'article[data-menu-item-id="{created_item_id}"]'
                            '[data-stock-qty="2"]'
                        )
                        await _wait_for_selector(cdp, sel_2, timeout_seconds=8.0)
                        text_2 = str(
                            await cdp.evaluate(
                                f"document.querySelector({json.dumps(sel_2)})?.innerText || ''"
                            )
                        )
                        assert "Low Stock (2)" in text_2

                        # Order 2: deduct remaining 2 units (2 -> 0, Sold Out badge)
                        o2 = await client.post(
                            f"{base}/api/v1/orders",
                            headers={
                                "Authorization": f"Bearer {waiter_tok}",
                                "Idempotency-Key": str(uuid4()),
                            },
                            json={
                                "table_id": table_id,
                                "items": [{"menu_item_id": created_item_id, "quantity": 2}],
                            },
                        )
                        assert o2.status_code == 201, o2.text
                        order_ids.append(o2.json()["order_id"])

                        sel_0 = (
                            f'article[data-menu-item-id="{created_item_id}"]'
                            '[data-stock-qty="0"]'
                        )
                        await _wait_for_selector(cdp, sel_0, timeout_seconds=8.0)
                        text_0 = str(
                            await cdp.evaluate(
                                f"document.querySelector({json.dumps(sel_0)})?.innerText || ''"
                            )
                        )
                        assert "Sold Out" in text_0
                finally:
                    if proc.returncode is None:
                        proc.terminate()
                        try:
                            await asyncio.wait_for(proc.wait(), timeout=5.0)
                        except TimeoutError:
                            proc.kill()
                            await proc.wait()
        finally:
            await _cleanup(
                client,
                base,
                table_id=table_id,
                order_ids=order_ids,
                item_id=created_item_id,
                mgr_tok=mgr_tok,
                waiter_tok=waiter_tok,
                chef_tok=chef_tok,
                cashier_tok=cashier_tok,
                sessions_to_logout=sessions_to_logout,
            )
