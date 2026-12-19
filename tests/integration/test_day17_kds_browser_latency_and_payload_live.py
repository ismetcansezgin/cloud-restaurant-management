"""Live Day 17 KDS latency & WebSocket payload verification (TLS 1.3 WSS + two-context CDP).

Measures:
1. Raw WSS wire compactness (`new_order` strips null notes, keeps UTF-8 Turkish text, no whitespace)
   and `order_created` -> Chef KDS frame delivery latency (`< 1000 ms`, `NFR-1`).
2. Real browser-to-browser latency across two isolated Chromium BrowserContexts:
   Waiter `/waiter` order submit -> Chef `/kds` pulsing ticket card DOM render (`< 1000 ms`),
   followed by Chef clicking `Mark Ready` -> ticket removed & Waiter Ready banner shown.
"""

from __future__ import annotations

import asyncio
import json
import os
import ssl
import tempfile
import time
from datetime import datetime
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


async def _pick_table_and_two_items(
    client: httpx.AsyncClient,
    base_url: str,
    *,
    waiter_token: str,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    snap_res = await client.get(
        f"{base_url}/api/v1/orders/snapshot?channels=tables",
        headers={"Authorization": f"Bearer {waiter_token}"},
    )
    assert snap_res.status_code == 200
    snap = snap_res.json()
    table = next(
        (t for t in snap["tables"] if t["status"] == "empty" and t["active_order_count"] == 0),
        None,
    )
    available = [m for m in snap["menu_items"] if not m["is_sold_out"] and m["stock_qty"] >= 3]
    assert table is not None, "Expected a clean empty table"
    assert len(available) >= 2, "Expected at least two in-stock menu items"
    return table, available[0], available[1]


async def _recv_raw_matching(
    ws: Any,
    *,
    event_name: str,
    order_id: str,
    timeout_seconds: float = 1.0,
) -> tuple[str, dict[str, Any], float]:
    start = time.perf_counter()
    deadline = start + timeout_seconds
    while True:
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            raise AssertionError(
                f"Timed out after {timeout_seconds:.2f}s waiting for {event_name} ({order_id})"
            )
        raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
        parsed = json.loads(raw)
        if parsed.get("event") == event_name and parsed.get("order_id") == order_id:
            return str(raw), parsed, (time.perf_counter() - start) * 1000.0


@pytest.mark.asyncio
async def test_live_day17_ws_payload_compactness_and_order_to_kds_latency_under_1s(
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
        waiter_tok = waiter_session["access_token"]
        chef_tok = chef_session["access_token"]
        cashier_tok = cashier_session["access_token"]

        table, item1, item2 = await _pick_table_and_two_items(
            client, live_tls_base_url, waiter_token=waiter_tok
        )
        table_id = table["id"]

        ws_chef = await websockets.connect(
            f"{wss_base}/ws?token={chef_tok}&channels=kds",
            ssl=tls_ctx,
            origin="https://localhost",  # type: ignore[arg-type]
            open_timeout=10,
            ping_interval=None,
        )
        ws_waiter = await websockets.connect(
            f"{wss_base}/ws?token={waiter_tok}&channels=tables,kds",
            ssl=tls_ctx,
            origin="https://localhost",  # type: ignore[arg-type]
            open_timeout=10,
            ping_interval=None,
        )
        try:
            assert json.loads(await asyncio.wait_for(ws_chef.recv(), timeout=5.0))["type"] == (
                "connected"
            )
            assert json.loads(await asyncio.wait_for(ws_waiter.recv(), timeout=5.0))["type"] == (
                "connected"
            )

            # Submit order with 1 no-note item and 1 Turkish UTF-8 noted item
            turkish_note = "Az acılı, soğansız"
            order_res = await client.post(
                f"{live_tls_base_url}/api/v1/orders",
                json={
                    "table_id": table_id,
                    "items": [
                        {"menu_item_id": item1["id"], "quantity": 1},
                        {"menu_item_id": item2["id"], "quantity": 1, "notes": turkish_note},
                    ],
                },
                headers={"Authorization": f"Bearer {waiter_tok}", "Idempotency-Key": str(uuid4())},
            )
            assert order_res.status_code == 201
            order_id = order_res.json()["order_id"]

            raw_new_order, parsed_new_order, kds_latency_ms = await _recv_raw_matching(
                ws_chef,
                event_name="new_order",
                order_id=order_id,
                timeout_seconds=1.0,
            )
            frame_bytes = len(raw_new_order.encode("utf-8"))
            assert kds_latency_ms < 1000.0
            assert frame_bytes < 550, f"Expected compact new_order frame <550B, got {frame_bytes}B"
            assert '"notes":null' not in raw_new_order
            assert '"event":"new_order"' in raw_new_order
            assert "\\u" not in raw_new_order
            assert turkish_note in raw_new_order
            assert "notes" not in parsed_new_order["items"][0]
            assert parsed_new_order["items"][1]["notes"] == turkish_note

            # Mark order ready -> verify compact order_ready wire frame reaches Waiter < 1s
            ready_res = await client.patch(
                f"{live_tls_base_url}/api/v1/orders/{order_id}/ready",
                headers={"Authorization": f"Bearer {chef_tok}"},
            )
            assert ready_res.status_code == 200

            raw_ready, _, ready_latency_ms = await _recv_raw_matching(
                ws_waiter,
                event_name="order_ready",
                order_id=order_id,
                timeout_seconds=1.0,
            )
            ready_bytes = len(raw_ready.encode("utf-8"))
            assert ready_latency_ms < 1000.0
            assert ready_bytes < 300, (
                f"Expected compact order_ready frame <300B, got {ready_bytes}B"
            )

            # Clean up table bill
            close_res = await client.post(
                f"{live_tls_base_url}/api/v1/bills/close",
                json={"table_id": table_id, "payment_method": "card"},
                headers={"Authorization": f"Bearer {cashier_tok}"},
            )
            assert close_res.status_code == 201
        finally:
            await ws_chef.close()
            await ws_waiter.close()


@pytest.mark.asyncio
async def test_live_day17_browser_to_browser_waiter_to_kds_render_delta_and_mark_ready_cdp(
    live_tls_base_url: str,
) -> None:
    binary = find_chromium_binary()
    if binary is None:
        pytest.skip("No headless Chrome/Chromium binary available for browser-to-browser test.")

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
        cashier_tok = cashier_session["access_token"]

        table, item1, _ = await _pick_table_and_two_items(
            client, normalized_base, waiter_token=waiter_tok
        )
        table_id = table["id"]
        table_number = table["table_number"]

        port = _pick_free_port()
        with tempfile.TemporaryDirectory(
            prefix="crm-kds-latency-cdp-",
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
            chef_ctx_id: str | None = None
            try:
                ws_url_waiter = await _wait_for_cdp_page_ws_url(port)
                async with websockets.connect(
                    ws_url_waiter,
                    max_size=4 * 1024 * 1024,
                ) as raw_ws_waiter:
                    cdp_waiter = _CdpClient(raw_ws_waiter)
                    await cdp_waiter.send("Page.enable")
                    await cdp_waiter.send("Runtime.enable")

                    # Seed Waiter session in default BrowserContext -> /waiter
                    await cdp_waiter.send("Page.navigate", {"url": f"{normalized_base}/login"})
                    await _wait_for_selector(cdp_waiter, "form")
                    await cdp_waiter.evaluate(
                        f"""
                        (() => {{
                          window.localStorage.setItem(
                            'crm_access_token',
                            {json.dumps(waiter_session["access_token"])}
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

                    # Isolated BrowserContext for Chef so localStorage never collides with Waiter
                    created_ctx = await cdp_waiter.send("Target.createBrowserContext")
                    chef_ctx_id = str(created_ctx["browserContextId"])
                    created_chef_target = await cdp_waiter.send(
                        "Target.createTarget",
                        {
                            "url": f"{normalized_base}/login",
                            "browserContextId": chef_ctx_id,
                        },
                    )
                    chef_target_id = str(created_chef_target["targetId"])

                    ws_url_chef = ""
                    async with httpx.AsyncClient(timeout=2.0) as local_http:
                        deadline = time.perf_counter() + 10.0
                        while time.perf_counter() < deadline:
                            targets = (
                                await local_http.get(f"http://127.0.0.1:{port}/json/list")
                            ).json()
                            match = next(
                                (
                                    t
                                    for t in targets
                                    if t.get("id") == chef_target_id
                                    and t.get("webSocketDebuggerUrl")
                                ),
                                None,
                            )
                            if match:
                                ws_url_chef = str(match["webSocketDebuggerUrl"])
                                break
                            await asyncio.sleep(0.1)
                    assert ws_url_chef, "Timed out resolving isolated Chef KDS tab CDP URL"

                    await cdp_waiter.send("Page.navigate", {"url": f"{normalized_base}/waiter"})

                    async with websockets.connect(
                        ws_url_chef,
                        max_size=4 * 1024 * 1024,
                    ) as raw_ws_chef:
                        cdp_chef = _CdpClient(raw_ws_chef)
                        await cdp_chef.send("Page.enable")
                        await cdp_chef.send("Runtime.enable")

                        await _wait_for_selector(cdp_chef, "form")
                        await cdp_chef.evaluate(
                            f"""
                            (() => {{
                              window.localStorage.removeItem('crm_kds_audio_muted');
                              window.localStorage.setItem(
                                'crm_access_token',
                                {json.dumps(chef_session["access_token"])}
                              );
                              window.localStorage.setItem(
                                'crm_refresh_token',
                                {json.dumps(chef_session["refresh_token"])}
                              );
                              window.localStorage.setItem(
                                'crm_user',
                                {json.dumps(json.dumps(chef_session["user"]))}
                              );
                              return true;
                            }})()
                            """
                        )
                        await cdp_chef.send("Page.navigate", {"url": f"{normalized_base}/kds"})

                        connected_sel = (
                            '[data-testid="ws-connection-badge"][data-ws-status="connected"]'
                        )
                        empty_sel = f'[data-table-id="{table_id}"][data-table-status="empty"]'
                        await asyncio.gather(
                            _wait_for_selector(cdp_waiter, connected_sel, timeout_seconds=12.0),
                            _wait_for_selector(cdp_chef, connected_sel, timeout_seconds=12.0),
                        )
                        await _wait_for_selector(cdp_waiter, empty_sel, timeout_seconds=12.0)

                        # Install MutationObserver on Chef /kds to timestamp exact DOM render time
                        await cdp_chef.evaluate(
                            """
                            (() => {
                              window.__KDS_RENDER_TS__ = {};
                              const record = (node) => {
                                if (!node || node.nodeType !== 1) return;
                                const cards = node.matches?.('article[data-order-id]')
                                  ? [node]
                                  : Array.from(
                                      node.querySelectorAll?.('article[data-order-id]') || []
                                    );
                                for (const card of cards) {
                                  const oid = card.getAttribute('data-order-id');
                                  if (oid && !(oid in window.__KDS_RENDER_TS__)) {
                                    window.__KDS_RENDER_TS__[oid] = Date.now();
                                  }
                                }
                              };
                              new MutationObserver((muts) => {
                                for (const m of muts) {
                                  for (const n of m.addedNodes) record(n);
                                }
                              }).observe(document.body, { childList: true, subtree: true });
                              return true;
                            })()
                            """
                        )

                        # Submit order from inside Waiter tab via fetch (real browser->browser)
                        submit_result = await cdp_waiter.evaluate(
                            f"""
                            (async () => {{
                              const tSubmitMs = Date.now();
                              const token = window.localStorage.getItem('crm_access_token');
                              const res = await fetch('/api/v1/orders', {{
                                method: 'POST',
                                headers: {{
                                  'Content-Type': 'application/json',
                                  'Authorization': 'Bearer ' + token,
                                  'Idempotency-Key': crypto.randomUUID(),
                                }},
                                body: JSON.stringify({{
                                  table_id: {json.dumps(table_id)},
                                  items: [{{
                                    menu_item_id: {json.dumps(item1["id"])},
                                    quantity: 1,
                                  }}],
                                }}),
                              }});
                              if (res.status !== 201) {{
                                const body = await res.text();
                                throw new Error('Order POST failed: ' + res.status + ' ' + body);
                              }}
                              const data = await res.json();
                              return {{
                                tSubmitMs,
                                orderId: data.order_id,
                                createdAt: data.created_at,
                              }};
                            }})()
                            """
                        )
                        order_id = str(submit_result["orderId"])
                        t_submit_ms = float(submit_result["tSubmitMs"])
                        created_at_ms = (
                            datetime.fromisoformat(
                                str(submit_result["createdAt"]).replace("Z", "+00:00")
                            ).timestamp()
                            * 1000.0
                        )

                        # Wait for KDS ticket DOM render on Chef tab and verify < 1000 ms delta
                        card_sel = f'article[data-order-id="{order_id}"]'
                        await _wait_for_selector(cdp_chef, card_sel, timeout_seconds=5.0)
                        t_render_ms = await cdp_chef.evaluate(
                            f"window.__KDS_RENDER_TS__[{json.dumps(order_id)}] || Date.now()"
                        )
                        browser_to_browser_ms = float(t_render_ms) - t_submit_ms
                        server_to_render_ms = float(t_render_ms) - created_at_ms
                        assert browser_to_browser_ms < 1000.0, (
                            f"Browser-to-browser order->KDS took {browser_to_browser_ms:.0f}ms"
                        )
                        assert server_to_render_ms < 1000.0, (
                            f"Server created_at->KDS render took {server_to_render_ms:.0f}ms"
                        )

                        # Click Mark Ready on Chef KDS card -> disappears & Waiter banner appears
                        await cdp_chef.evaluate(
                            f"""
                            (() => {{
                              const card = document.querySelector({json.dumps(card_sel)});
                              const btn = Array.from(card.querySelectorAll('button'))
                                .find((b) => (b.textContent || '').trim() === 'Mark Ready');
                              if (!btn) throw new Error('Mark Ready button not found on KDS card');
                              btn.click();
                              return true;
                            }})()
                            """
                        )

                        deadline = time.perf_counter() + 3.0
                        removed_from_kds = False
                        waiter_banner_seen = False
                        expected_banner = f"Table {table_number} order is Ready"
                        while time.perf_counter() < deadline:
                            if not removed_from_kds:
                                exists = await cdp_chef.evaluate(
                                    f"Boolean(document.querySelector({json.dumps(card_sel)}))"
                                )
                                removed_from_kds = not bool(exists)
                            if not waiter_banner_seen:
                                waiter_banner_seen = bool(
                                    await cdp_waiter.evaluate(
                                        "Array.from(document.querySelectorAll("
                                        "'[data-testid=\"waiter-ready-banner\"]'))"
                                        ".some(b => (b.textContent || '').includes("
                                        f"{json.dumps(expected_banner)}))"
                                    )
                                )
                            if removed_from_kds and waiter_banner_seen:
                                break
                            await asyncio.sleep(0.05)

                        assert removed_from_kds, "Ticket did not clear from /kds after Mark Ready"
                        assert waiter_banner_seen, (
                            f"Waiter tab did not show '{expected_banner}' after Chef Mark Ready"
                        )

                        # Clean up table bill
                        close_res = await client.post(
                            f"{normalized_base}/api/v1/bills/close",
                            json={"table_id": table_id, "payment_method": "cash"},
                            headers={"Authorization": f"Bearer {cashier_tok}"},
                        )
                        assert close_res.status_code == 201
            finally:
                if proc.returncode is None:
                    proc.terminate()
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=5.0)
                    except TimeoutError:
                        proc.kill()
                        await proc.wait()
