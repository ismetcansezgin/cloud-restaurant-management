"""Live Day 15 & 16 integration suite: multi-tab Waiter sync, 400 sold-out, & order_ready.

Executes against the live Docker Compose stack behind Nginx TLS 1.3 (`LIVE_TLS_BASE_URL`)
and optionally drives two simultaneous headless Chromium Waiter tabs via CDP when Chromium
is installed (`scripts.verify_viewport_css.find_chromium_binary()`).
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


def _table_status_pred(table_id: str, expected_status: str) -> Any:
    def _matches(msg: dict[str, Any]) -> bool:
        return (
            msg.get("event") == "table_status_changed"
            and msg.get("table_id") == table_id
            and msg.get("status") == expected_status
        )

    return _matches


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


async def _login_full(
    client: httpx.AsyncClient,
    base_url: str,
    *,
    tenant_slug: str,
    email: str,
) -> dict[str, Any]:
    password = os.getenv("SEED_DEFAULT_PASSWORD", "DemoPass123!")
    resp = await client.post(
        f"{base_url}/api/v1/auth/login",
        json={"tenant_slug": tenant_slug, "email": email, "password": password},
    )
    assert resp.status_code == 200, f"Login failed for {email}: {resp.status_code} {resp.text}"
    return dict(resp.json())


async def _pick_clean_table_and_items(
    client: httpx.AsyncClient,
    base_url: str,
    *,
    waiter_token: str,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    snap_res = await client.get(
        f"{base_url}/api/v1/orders/snapshot?channels=tables",
        headers={"Authorization": f"Bearer {waiter_token}"},
    )
    assert snap_res.status_code == 200, f"Snapshot failed: {snap_res.status_code} {snap_res.text}"
    snap = snap_res.json()

    empty_table = next(
        (t for t in snap["tables"] if t["status"] == "empty" and t["active_order_count"] == 0),
        None,
    )
    in_stock_item = next(
        (m for m in snap["menu_items"] if not m["is_sold_out"] and m["stock_qty"] >= 5),
        None,
    )
    sold_out_item = next((m for m in snap["menu_items"] if m["is_sold_out"]), None)

    assert empty_table is not None, "Expected at least one clean empty table"
    assert in_stock_item is not None, "Expected an in-stock menu item (stock_qty >= 5)"
    assert sold_out_item is not None, "Expected a seeded sold-out menu item (stock_qty == 0)"
    return empty_table, in_stock_item, sold_out_item


async def _recv_matching_events(
    ws: Any,
    *,
    expected_checks: list[Any],
    timeout_seconds: float = 1.0,
) -> tuple[list[dict[str, Any]], float]:
    start = time.perf_counter()
    deadline = start + timeout_seconds
    matched: list[dict[str, Any]] = []
    remaining_checks = list(expected_checks)

    while remaining_checks:
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            raise AssertionError(
                f"Timed out after {timeout_seconds:.2f}s waiting for WS events; "
                f"matched={matched}, remaining_predicates={len(remaining_checks)}"
            )
        raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
        msg = json.loads(raw)
        if msg.get("type") == "pong":
            continue
        for idx, pred in enumerate(remaining_checks):
            if pred(msg):
                matched.append(msg)
                remaining_checks.pop(idx)
                break

    return matched, time.perf_counter() - start


async def _drain_no_events(ws: Any, *, wait_seconds: float = 0.25) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    deadline = time.perf_counter() + wait_seconds
    while time.perf_counter() < deadline:
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            break
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
        except TimeoutError:
            break
        msg = json.loads(raw)
        if msg.get("type") != "pong":
            events.append(msg)
    return events


@pytest.mark.asyncio
async def test_live_day15_multitab_waiter_table_status_sync_and_double_click_idempotency(
    live_tls_base_url: str,
) -> None:
    tls_ctx = _strict_tls13_context()
    wss_base = _to_wss_base_url(live_tls_base_url)

    async with httpx.AsyncClient(verify=tls_ctx, timeout=15.0) as client:
        waiter_session = await _login_full(
            client, live_tls_base_url, tenant_slug="bistro-istanbul", email="waiter@bistro.local"
        )
        chef_session = await _login_full(
            client, live_tls_base_url, tenant_slug="bistro-istanbul", email="chef@bistro.local"
        )
        cashier_session = await _login_full(
            client, live_tls_base_url, tenant_slug="bistro-istanbul", email="cashier@bistro.local"
        )
        tenant_b_waiter = await _login_full(
            client, live_tls_base_url, tenant_slug="aegean-kitchen", email="waiter@aegean.local"
        )

        waiter_tok = waiter_session["access_token"]
        tenant_a_id = waiter_session["user"]["tenant_id"]
        chef_tok = chef_session["access_token"]
        cashier_tok = cashier_session["access_token"]
        tenant_b_tok = tenant_b_waiter["access_token"]
        tenant_b_id = tenant_b_waiter["user"]["tenant_id"]

        table, in_stock_item, _ = await _pick_clean_table_and_items(
            client, live_tls_base_url, waiter_token=waiter_tok
        )
        table_id = table["id"]
        table_number = table["table_number"]
        initial_stock = in_stock_item["stock_qty"]

        ws_tab1 = await websockets.connect(
            f"{wss_base}/ws?token={waiter_tok}&channels=tables,kds",
            ssl=tls_ctx,
            origin="https://localhost",  # type: ignore[arg-type]
            open_timeout=10,
            ping_interval=None,
        )
        ws_tab2 = await websockets.connect(
            f"{wss_base}/ws?token={waiter_tok}&channels=tables,kds",
            ssl=tls_ctx,
            origin="https://localhost",  # type: ignore[arg-type]
            open_timeout=10,
            ping_interval=None,
        )
        ws_b_observer = await websockets.connect(
            f"{wss_base}/ws?token={tenant_b_tok}&channels=tables,kds",
            ssl=tls_ctx,
            origin="https://localhost",  # type: ignore[arg-type]
            open_timeout=10,
            ping_interval=None,
        )
        try:
            for sock, expected_tid in (
                (ws_tab1, tenant_a_id),
                (ws_tab2, tenant_a_id),
                (ws_b_observer, tenant_b_id),
            ):
                hello = json.loads(await asyncio.wait_for(sock.recv(), timeout=5.0))
                assert hello["type"] == "connected"
                assert hello["tenant_id"] == expected_tid

            # 1. Empty -> Occupied propagates to both Waiter tabs in < 1s
            seat_res = await client.patch(
                f"{live_tls_base_url}/api/v1/tables/{table_id}",
                json={"status": "occupied"},
                headers={"Authorization": f"Bearer {waiter_tok}"},
            )
            assert seat_res.status_code == 200

            is_occupied = _table_status_pred(table_id, "occupied")
            (_, dt1), (_, dt2) = await asyncio.gather(
                _recv_matching_events(ws_tab1, expected_checks=[is_occupied], timeout_seconds=1.0),
                _recv_matching_events(ws_tab2, expected_checks=[is_occupied], timeout_seconds=1.0),
            )
            assert dt1 < 1.0 and dt2 < 1.0

            # 2. Double-click idempotent order submit creates 1 order & flips both tabs Yellow < 1s
            idem_key = str(uuid4())
            payload = {
                "table_id": table_id,
                "items": [{"menu_item_id": in_stock_item["id"], "quantity": 1}],
            }
            headers = {"Authorization": f"Bearer {waiter_tok}", "Idempotency-Key": idem_key}
            res1, res2 = await asyncio.gather(
                client.post(f"{live_tls_base_url}/api/v1/orders", json=payload, headers=headers),
                client.post(f"{live_tls_base_url}/api/v1/orders", json=payload, headers=headers),
            )
            assert res1.status_code in (200, 201)
            assert res2.status_code in (200, 201)
            order_id = res1.json()["order_id"]
            assert res2.json()["order_id"] == order_id

            # Stock deducted exactly once despite double-click
            snap_after_order = await client.get(
                f"{live_tls_base_url}/api/v1/orders/snapshot?channels=tables",
                headers={"Authorization": f"Bearer {waiter_tok}"},
            )
            updated_item = next(
                m
                for m in snap_after_order.json()["menu_items"]
                if m["id"] == in_stock_item["id"]
            )
            assert updated_item["stock_qty"] == initial_stock - 1

            is_awaiting = _table_status_pred(table_id, "awaiting_order")
            (_, dt1), (_, dt2) = await asyncio.gather(
                _recv_matching_events(ws_tab1, expected_checks=[is_awaiting], timeout_seconds=1.0),
                _recv_matching_events(ws_tab2, expected_checks=[is_awaiting], timeout_seconds=1.0),
            )
            assert dt1 < 1.0 and dt2 < 1.0

            # 3. Chef Mark Ready -> both tabs get order_ready & table_status_changed(occupied)
            ready_res = await client.patch(
                f"{live_tls_base_url}/api/v1/orders/{order_id}/ready",
                headers={"Authorization": f"Bearer {chef_tok}"},
            )
            assert ready_res.status_code == 200

            def is_order_ready(m: dict[str, Any]) -> bool:
                return (
                    m.get("event") == "order_ready"
                    and m.get("order_id") == order_id
                    and m.get("table_id") == table_id
                    and m.get("table_number") == table_number
                )

            (_, dt1), (_, dt2) = await asyncio.gather(
                _recv_matching_events(
                    ws_tab1, expected_checks=[is_order_ready, is_occupied], timeout_seconds=1.0
                ),
                _recv_matching_events(
                    ws_tab2, expected_checks=[is_order_ready, is_occupied], timeout_seconds=1.0
                ),
            )
            assert dt1 < 1.0 and dt2 < 1.0

            # 4. Cashier Close Bill -> both Waiter tabs turn Empty (Green) in < 1s
            close_res = await client.post(
                f"{live_tls_base_url}/api/v1/bills/close",
                json={"table_id": table_id, "payment_method": "card"},
                headers={"Authorization": f"Bearer {cashier_tok}"},
            )
            assert close_res.status_code == 201

            is_empty = _table_status_pred(table_id, "empty")
            (_, dt1), (_, dt2) = await asyncio.gather(
                _recv_matching_events(ws_tab1, expected_checks=[is_empty], timeout_seconds=1.0),
                _recv_matching_events(ws_tab2, expected_checks=[is_empty], timeout_seconds=1.0),
            )
            assert dt1 < 1.0 and dt2 < 1.0

            # 5. Tenant B observer received 0 events
            assert await _drain_no_events(ws_b_observer, wait_seconds=0.25) == []
        finally:
            await ws_tab1.close()
            await ws_tab2.close()
            await ws_b_observer.close()


@pytest.mark.asyncio
async def test_live_day16_soldout_400_and_order_ready_waiter_integration(
    live_tls_base_url: str,
) -> None:
    tls_ctx = _strict_tls13_context()
    async with httpx.AsyncClient(verify=tls_ctx, timeout=15.0) as client:
        waiter_session = await _login_full(
            client, live_tls_base_url, tenant_slug="bistro-istanbul", email="waiter@bistro.local"
        )
        chef_session = await _login_full(
            client, live_tls_base_url, tenant_slug="bistro-istanbul", email="chef@bistro.local"
        )
        cashier_session = await _login_full(
            client, live_tls_base_url, tenant_slug="bistro-istanbul", email="cashier@bistro.local"
        )
        waiter_tok = waiter_session["access_token"]
        chef_tok = chef_session["access_token"]
        cashier_tok = cashier_session["access_token"]

        table, in_stock_item, sold_out_item = await _pick_clean_table_and_items(
            client, live_tls_base_url, waiter_token=waiter_tok
        )
        table_id = table["id"]

        # 1. Ordering a 0-stock item returns deterministic 400 payload for Waiter UI
        sold_res = await client.post(
            f"{live_tls_base_url}/api/v1/orders",
            json={
                "table_id": table_id,
                "items": [{"menu_item_id": sold_out_item["id"], "quantity": 1}],
            },
            headers={"Authorization": f"Bearer {waiter_tok}", "Idempotency-Key": str(uuid4())},
        )
        assert sold_res.status_code == 400
        assert sold_res.json() == {
            "detail": "This item is currently sold out",
            "menu_item_id": sold_out_item["id"],
        }

        # 2. Requesting more units than remaining stock also rolls back with exact 400 payload
        over_qty = in_stock_item["stock_qty"] + 25
        over_res = await client.post(
            f"{live_tls_base_url}/api/v1/orders",
            json={
                "table_id": table_id,
                "items": [{"menu_item_id": in_stock_item["id"], "quantity": over_qty}],
            },
            headers={"Authorization": f"Bearer {waiter_tok}", "Idempotency-Key": str(uuid4())},
        )
        assert over_res.status_code == 400
        assert over_res.json() == {
            "detail": "This item is currently sold out",
            "menu_item_id": in_stock_item["id"],
        }

        # Stock and table remain untouched after failed orders
        snap_check = await client.get(
            f"{live_tls_base_url}/api/v1/orders/snapshot?channels=tables",
            headers={"Authorization": f"Bearer {waiter_tok}"},
        )
        assert snap_check.status_code == 200
        checked_table = next(t for t in snap_check.json()["tables"] if t["id"] == table_id)
        checked_item = next(
            m for m in snap_check.json()["menu_items"] if m["id"] == in_stock_item["id"]
        )
        assert checked_table["status"] == "empty"
        assert checked_item["stock_qty"] == in_stock_item["stock_qty"]

        # 3. Valid Waiter order -> Chef Ready -> Snapshot ready_orders -> Delivered -> Close Bill
        ok_res = await client.post(
            f"{live_tls_base_url}/api/v1/orders",
            json={
                "table_id": table_id,
                "items": [{"menu_item_id": in_stock_item["id"], "quantity": 1}],
            },
            headers={"Authorization": f"Bearer {waiter_tok}", "Idempotency-Key": str(uuid4())},
        )
        assert ok_res.status_code == 201
        order_id = ok_res.json()["order_id"]

        assert (
            await client.patch(
                f"{live_tls_base_url}/api/v1/orders/{order_id}/ready",
                headers={"Authorization": f"Bearer {chef_tok}"},
            )
        ).status_code == 200

        ready_snap = await client.get(
            f"{live_tls_base_url}/api/v1/orders/snapshot?channels=kds",
            headers={"Authorization": f"Bearer {waiter_tok}"},
        )
        assert ready_snap.status_code == 200
        assert any(o["order_id"] == order_id for o in ready_snap.json()["ready_orders"])

        assert (
            await client.patch(
                f"{live_tls_base_url}/api/v1/orders/{order_id}/delivered",
                headers={"Authorization": f"Bearer {waiter_tok}"},
            )
        ).status_code == 200
        assert (
            await client.post(
                f"{live_tls_base_url}/api/v1/bills/close",
                json={"table_id": table_id, "payment_method": "cash"},
                headers={"Authorization": f"Bearer {cashier_tok}"},
            )
        ).status_code == 201


@pytest.mark.asyncio
async def test_live_day15_16_two_browser_tabs_waiter_ui_sync_cdp(
    live_tls_base_url: str,
) -> None:
    binary = find_chromium_binary()
    if binary is None:
        pytest.skip("No headless Chrome/Chromium binary installed for two-tab CDP browser test.")

    tls_ctx = _strict_tls13_context()
    normalized_base = live_tls_base_url.rstrip("/")

    async with httpx.AsyncClient(verify=tls_ctx, timeout=15.0) as client:
        waiter_session = await _login_full(
            client, normalized_base, tenant_slug="bistro-istanbul", email="waiter@bistro.local"
        )
        chef_session = await _login_full(
            client, normalized_base, tenant_slug="bistro-istanbul", email="chef@bistro.local"
        )
        cashier_session = await _login_full(
            client, normalized_base, tenant_slug="bistro-istanbul", email="cashier@bistro.local"
        )
        waiter_tok = waiter_session["access_token"]
        chef_tok = chef_session["access_token"]
        cashier_tok = cashier_session["access_token"]

        table, in_stock_item, _ = await _pick_clean_table_and_items(
            client, normalized_base, waiter_token=waiter_tok
        )
        table_id = table["id"]
        table_number = table["table_number"]

        port = _pick_free_port()
        with tempfile.TemporaryDirectory(
            prefix="crm-waiter-2tab-cdp-",
            ignore_cleanup_errors=True,
        ) as profile_dir:
            proc = await asyncio.create_subprocess_exec(
                binary,
                "--headless=new",
                "--disable-gpu",
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--ignore-certificate-errors",
                "--no-first-run",
                "--no-default-browser-check",
                f"--remote-debugging-port={port}",
                f"--user-data-dir={profile_dir}",
                "about:blank",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                ws_url_1 = await _wait_for_cdp_page_ws_url(port)
                async with websockets.connect(ws_url_1, max_size=4 * 1024 * 1024) as raw_ws1:
                    cdp1 = _CdpClient(raw_ws1)
                    await cdp1.send("Page.enable")
                    await cdp1.send("Runtime.enable")

                    # Seed Waiter auth session on origin, then open /waiter in Tab 1 & Tab 2
                    await cdp1.send("Page.navigate", {"url": f"{normalized_base}/login"})
                    await _wait_for_selector(cdp1, "form")
                    await cdp1.evaluate(
                        f"""
                        (() => {{
                          window.localStorage.setItem(
                            'crm_access_token',
                            {json.dumps(waiter_tok)}
                          );
                          window.localStorage.setItem(
                            'crm_refresh_token',
                            {json.dumps(waiter_session["refresh_token"])}
                          );
                          window.localStorage.setItem(
                            'crm_user',
                            {json.dumps(json.dumps(waiter_session["user"]))}
                          );
                          return true;
                        }})()
                        """
                    )

                    created_tab2 = await cdp1.send(
                        "Target.createTarget", {"url": f"{normalized_base}/waiter"}
                    )
                    target2_id = created_tab2["targetId"]

                    ws_url_2 = ""
                    async with httpx.AsyncClient(timeout=2.0) as local_http:
                        deadline = time.perf_counter() + 10.0
                        while time.perf_counter() < deadline:
                            targets = (await local_http.get(f"http://127.0.0.1:{port}/json/list")).json()
                            match = next(
                                (
                                    t
                                    for t in targets
                                    if t.get("id") == target2_id and t.get("webSocketDebuggerUrl")
                                ),
                                None,
                            )
                            if match:
                                ws_url_2 = str(match["webSocketDebuggerUrl"])
                                break
                            await asyncio.sleep(0.1)
                    assert ws_url_2, "Timed out resolving second Waiter browser tab CDP URL"

                    await cdp1.send("Page.navigate", {"url": f"{normalized_base}/waiter"})

                    async with websockets.connect(ws_url_2, max_size=4 * 1024 * 1024) as raw_ws2:
                        cdp2 = _CdpClient(raw_ws2)
                        await cdp2.send("Page.enable")
                        await cdp2.send("Runtime.enable")

                        connected_sel = (
                            '[data-testid="ws-connection-badge"][data-ws-status="connected"]'
                        )
                        empty_sel = f'[data-table-id="{table_id}"][data-table-status="empty"]'
                        await asyncio.gather(
                            _wait_for_selector(cdp1, connected_sel, timeout_seconds=12.0),
                            _wait_for_selector(cdp2, connected_sel, timeout_seconds=12.0),
                        )
                        await asyncio.gather(
                            _wait_for_selector(cdp1, empty_sel, timeout_seconds=12.0),
                            _wait_for_selector(cdp2, empty_sel, timeout_seconds=12.0),
                        )

                        async def _wait_dom_both(expr: str, label: str) -> float:
                            t0 = time.perf_counter()
                            deadline = t0 + 3.0
                            while time.perf_counter() < deadline:
                                ok1, ok2 = await asyncio.gather(
                                    cdp1.evaluate(expr),
                                    cdp2.evaluate(expr),
                                )
                                if ok1 and ok2:
                                    return time.perf_counter() - t0
                                await asyncio.sleep(0.05)
                            raise AssertionError(f"Two-tab Waiter DOM did not converge for {label}")

                        # 1. Submit Waiter order -> both browser tabs turn Yellow without reloading
                        order_res = await client.post(
                            f"{normalized_base}/api/v1/orders",
                            json={
                                "table_id": table_id,
                                "items": [{"menu_item_id": in_stock_item["id"], "quantity": 1}],
                            },
                            headers={
                                "Authorization": f"Bearer {waiter_tok}",
                                "Idempotency-Key": str(uuid4()),
                            },
                        )
                        assert order_res.status_code == 201
                        order_id = order_res.json()["order_id"]

                        awaiting_expr = (
                            "document.querySelector("
                            f"{json.dumps(f'[data-table-id=\"{table_id}\"]')}"
                            ")?.getAttribute('data-table-status') === 'awaiting_order'"
                        )
                        await _wait_dom_both(awaiting_expr, "awaiting_order")

                        # 2. Chef marks ready -> both tabs show Ready banner & Blue table status
                        assert (
                            await client.patch(
                                f"{normalized_base}/api/v1/orders/{order_id}/ready",
                                headers={"Authorization": f"Bearer {chef_tok}"},
                            )
                        ).status_code == 200

                        ready_text = f"Table {table_number} order is Ready"
                        ready_expr = (
                            "(() => {"
                            f"const el = document.querySelector('[data-table-id=\"{table_id}\"]');"
                            "const banners = Array.from(document.querySelectorAll("
                            "'[data-testid=\"waiter-ready-banner\"]'))"
                            ".map(b => b.textContent || '');"
                            f"return el?.getAttribute('data-table-status') === 'occupied' "
                            f"&& banners.some(t => t.includes({json.dumps(ready_text)}));"
                            "})()"
                        )
                        await _wait_dom_both(ready_expr, "order_ready + occupied")

                        # 3. Cashier closes bill -> both tabs flip table back to Empty (Green)
                        assert (
                            await client.post(
                                f"{normalized_base}/api/v1/bills/close",
                                json={"table_id": table_id, "payment_method": "card"},
                                headers={"Authorization": f"Bearer {cashier_tok}"},
                            )
                        ).status_code == 201

                        empty_expr = (
                            "document.querySelector("
                            f"{json.dumps(f'[data-table-id=\"{table_id}\"]')}"
                            ")?.getAttribute('data-table-status') === 'empty'"
                        )
                        await _wait_dom_both(empty_expr, "empty after bill close")
            finally:
                if proc.returncode is None:
                    proc.terminate()
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=5.0)
                    except TimeoutError:
                        proc.kill()
                        await proc.wait()
