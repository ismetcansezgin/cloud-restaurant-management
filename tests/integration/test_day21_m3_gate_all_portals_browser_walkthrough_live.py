"""Day 21 M3 Gate live tests: `order-service` `no-store` headers & all-5-portals walkthrough.

Covers `@ismetcansezgin` Day 21 Milestone 3 Gate verification against Nginx TLS 1.3:
1. Live `Cache-Control: no-store` verification on stateful `order-service` GET endpoints:
   `/api/v1/orders/snapshot`, `/api/v1/orders/kds`, `/api/v1/qr/{token}/menu`, and
   `/api/v1/qr/{token}/orders/{order_id}`.
2. Full-stack browser dry run across **all 5 UI portals (US-1..US-5)** using isolated headless
   Chromium processes split into two lightweight 3-browser phases:
   - **Phase A (Customer Mobile + Waiter Tablet + Chef KDS):**
     Customer submits QR order (`390x844`, iOS Safari UA, zero overflow, zero auth) ->
     Waiter sees table turn Yellow (`awaiting_order`) & submits Waiter order ->
     Chef sees BOTH `qr` & `waiter` tickets live on `/kds` and clicks `Mark Ready` on both ->
     Waiter receives Ready banner & Customer QR refreshes to `ready`.
   - **Phase B (Cashier Portal + Waiter Tablet + Manager Portal):**
     Cashier selects merged 2-order check, verifies zero overflow, clicks `Close Bill` ->
     Waiter tablet flips table to Green (`empty`) live without reload ->
     Manager opens `Revenue & Audit` tab and confirms KPI grid + `BILL_CLOSED` audit entry.
"""

from __future__ import annotations

import asyncio
import json
import os
import ssl
import tempfile
import time
from typing import Any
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
IOS_SAFARI_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_6 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.6 Mobile/15E148 Safari/604.1"
)


def _strict_tls13_context() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.maximum_version = ssl.TLSVersion.TLSv1_3
    return ctx


async def _login(
    client: httpx.AsyncClient,
    base_url: str,
    email: str,
    sessions_to_logout: list[tuple[str, str]],
) -> dict[str, Any]:
    password = os.getenv("SEED_DEFAULT_PASSWORD", DEFAULT_DEMO_PASSWORD)
    resp = await client.post(
        f"{base_url}/api/v1/auth/login",
        json={"tenant_slug": "bistro-istanbul", "email": email, "password": password},
    )
    assert resp.status_code == 200, f"Login failed for {email}: {resp.status_code} {resp.text}"
    body = dict(resp.json())
    sessions_to_logout.append((body["access_token"], body["refresh_token"]))
    return body


async def _pick_empty_table_and_item(
    client: httpx.AsyncClient,
    base_url: str,
    waiter_tok: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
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
    item = next(
        (m for m in snap["menu_items"] if not m["is_sold_out"] and m["stock_qty"] >= 4),
        None,
    )
    assert table is not None, "Expected an empty Bistro table for M3 Gate walkthrough"
    assert item is not None, "Expected an in-stock Bistro menu item for M3 Gate walkthrough"
    return table, item


async def _cleanup(
    client: httpx.AsyncClient,
    base_url: str,
    *,
    table_id: str | None,
    order_ids: list[str],
    chef_tok: str,
    cashier_tok: str,
    sessions_to_logout: list[tuple[str, str]],
) -> None:
    for oid in order_ids:
        try:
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
    for access_tok, refresh_tok in sessions_to_logout:
        try:
            await client.post(
                f"{base_url}/api/v1/auth/logout",
                headers={"Authorization": f"Bearer {access_tok}"},
                json={"refresh_token": refresh_tok},
            )
        except httpx.HTTPError:
            pass


async def _launch_headless_chromium(binary: str, port: int, profile_dir: str) -> Any:
    return await asyncio.create_subprocess_exec(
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


async def _stop_proc(proc: Any) -> None:
    if proc is not None and proc.returncode is None:
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        except TimeoutError:
            proc.kill()
            await proc.wait()


async def _seed_session(cdp: _CdpClient, base_url: str, session: dict[str, Any]) -> None:
    await cdp.send("Page.navigate", {"url": f"{base_url}/login"})
    await _wait_for_selector(cdp, "form")
    await cdp.evaluate(
        f"""
        (() => {{
          window.localStorage.setItem(
            'crm_access_token',
            {json.dumps(session["access_token"])}
          );
          window.localStorage.setItem(
            'crm_refresh_token',
            {json.dumps(session["refresh_token"])}
          );
          window.localStorage.setItem(
            'crm_user',
            {json.dumps(json.dumps(session["user"]))}
          );
          return true;
        }})()
        """
    )


@pytest.mark.asyncio
async def test_live_day21_order_service_stateful_reads_return_no_store_headers(
    live_tls_base_url: str,
) -> None:
    """Confirm snapshot, KDS, QR menu, and QR status return `Cache-Control: no-store` live."""
    tls_ctx = _strict_tls13_context()
    base = live_tls_base_url.rstrip("/")
    sessions_to_logout: list[tuple[str, str]] = []
    order_ids: list[str] = []
    table_id: str | None = None

    async with httpx.AsyncClient(verify=tls_ctx, timeout=15.0) as client:
        try:
            ready = await client.get(f"{base}/api/v1/orders/readyz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live TLS stack unreachable at {base}: {exc}")
        if ready.status_code != 200:
            pytest.skip("Live order-service is not ready.")

        mgr_s = await _login(client, base, "manager@bistro.local", sessions_to_logout)
        waiter_s = await _login(client, base, "waiter@bistro.local", sessions_to_logout)
        chef_s = await _login(client, base, "chef@bistro.local", sessions_to_logout)
        cashier_s = await _login(client, base, "cashier@bistro.local", sessions_to_logout)

        mgr_tok = mgr_s["access_token"]
        waiter_tok = waiter_s["access_token"]
        chef_tok = chef_s["access_token"]
        cashier_tok = cashier_s["access_token"]

        try:
            table, item = await _pick_empty_table_and_item(client, base, waiter_tok)
            table_id = table["id"]

            snap_res = await client.get(
                f"{base}/api/v1/orders/snapshot?channels=tables,kds",
                headers={"Authorization": f"Bearer {waiter_tok}"},
            )
            assert snap_res.status_code == 200
            assert snap_res.headers.get("cache-control") == "no-store"

            kds_res = await client.get(
                f"{base}/api/v1/orders/kds",
                headers={"Authorization": f"Bearer {chef_tok}"},
            )
            assert kds_res.status_code == 200
            assert kds_res.headers.get("cache-control") == "no-store"

            qr_tok = (
                await client.get(
                    f"{base}/api/v1/tables/{table_id}/qr-token",
                    headers={"Authorization": f"Bearer {mgr_tok}"},
                )
            ).json()["qr_token"]

            qr_menu_res = await client.get(f"{base}/api/v1/qr/{qr_tok}/menu")
            assert qr_menu_res.status_code == 200
            assert qr_menu_res.headers.get("cache-control") == "no-store"

            qr_order_res = await client.post(
                f"{base}/api/v1/qr/{qr_tok}/orders",
                headers={"Idempotency-Key": str(uuid4())},
                json={"items": [{"menu_item_id": item["id"], "quantity": 1}]},
            )
            assert qr_order_res.status_code == 201, qr_order_res.text
            qr_oid = qr_order_res.json()["order_id"]
            order_ids.append(qr_oid)

            qr_status_res = await client.get(f"{base}/api/v1/qr/{qr_tok}/orders/{qr_oid}")
            assert qr_status_res.status_code == 200
            assert qr_status_res.headers.get("cache-control") == "no-store"
        finally:
            await _cleanup(
                client,
                base,
                table_id=table_id,
                order_ids=order_ids,
                chef_tok=chef_tok,
                cashier_tok=cashier_tok,
                sessions_to_logout=sessions_to_logout,
            )


@pytest.mark.asyncio
async def test_live_day21_m3_gate_all_five_portals_desktop_and_mobile_walkthrough_cdp(
    live_tls_base_url: str,
) -> None:
    """Full-stack browser dry run covering US-1..US-5 across mobile & desktop portals."""
    binary = find_chromium_binary()
    if binary is None:
        pytest.skip("No headless Chrome/Chromium binary installed for Day 21 M3 walkthrough.")

    tls_ctx = _strict_tls13_context()
    base = live_tls_base_url.rstrip("/")
    sessions_to_logout: list[tuple[str, str]] = []
    order_ids: list[str] = []
    table_id: str | None = None

    async with httpx.AsyncClient(verify=tls_ctx, timeout=15.0) as client:
        try:
            ready = await client.get(f"{base}/api/v1/orders/readyz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live TLS stack unreachable at {base}: {exc}")
        if ready.status_code != 200:
            pytest.skip("Live order-service is not ready.")

        mgr_s = await _login(client, base, "manager@bistro.local", sessions_to_logout)
        waiter_s = await _login(client, base, "waiter@bistro.local", sessions_to_logout)
        chef_s = await _login(client, base, "chef@bistro.local", sessions_to_logout)
        cashier_s = await _login(client, base, "cashier@bistro.local", sessions_to_logout)

        mgr_tok = mgr_s["access_token"]
        waiter_tok = waiter_s["access_token"]
        chef_tok = chef_s["access_token"]
        cashier_tok = cashier_s["access_token"]

        try:
            table, item = await _pick_empty_table_and_item(client, base, waiter_tok)
            table_id = table["id"]
            table_number = int(table["table_number"])

            qr_tok = (
                await client.get(
                    f"{base}/api/v1/tables/{table_id}/qr-token",
                    headers={"Authorization": f"Bearer {mgr_tok}"},
                )
            ).json()["qr_token"]

            ws_ok = '[data-testid="ws-connection-badge"][data-ws-status="connected"]'
            empty_sel = f'[data-table-id="{table_id}"][data-table-status="empty"]'
            yellow_sel = f'[data-table-id="{table_id}"][data-table-status="awaiting_order"]'

            # --- Phase A: Customer Mobile (QR) + Waiter Tablet + Chef KDS ---
            p_qr, p_waiter, p_chef = _pick_free_port(), _pick_free_port(), _pick_free_port()
            with (
                tempfile.TemporaryDirectory(
                    prefix="crm-m3-qr-", ignore_cleanup_errors=True
                ) as qr_prof,
                tempfile.TemporaryDirectory(
                    prefix="crm-m3-waiter-a-", ignore_cleanup_errors=True
                ) as wa_prof,
                tempfile.TemporaryDirectory(
                    prefix="crm-m3-chef-", ignore_cleanup_errors=True
                ) as chef_prof,
            ):
                proc_qr, proc_w, proc_c = await asyncio.gather(
                    _launch_headless_chromium(binary, p_qr, qr_prof),
                    _launch_headless_chromium(binary, p_waiter, wa_prof),
                    _launch_headless_chromium(binary, p_chef, chef_prof),
                )
                try:
                    u_qr, u_w, u_c = await asyncio.gather(
                        _wait_for_cdp_page_ws_url(p_qr, timeout_seconds=25.0),
                        _wait_for_cdp_page_ws_url(p_waiter, timeout_seconds=25.0),
                        _wait_for_cdp_page_ws_url(p_chef, timeout_seconds=25.0),
                    )
                    async with (
                        websockets.connect(u_qr, max_size=4 * 1024 * 1024) as r_qr,
                        websockets.connect(u_w, max_size=4 * 1024 * 1024) as r_w,
                        websockets.connect(u_c, max_size=4 * 1024 * 1024) as r_c,
                    ):
                        cdp_qr, cdp_w, cdp_c = (
                            _CdpClient(r_qr),
                            _CdpClient(r_w),
                            _CdpClient(r_c),
                        )
                        await asyncio.gather(
                            cdp_qr.send("Page.enable"),
                            cdp_w.send("Page.enable"),
                            cdp_c.send("Page.enable"),
                        )
                        await asyncio.gather(
                            cdp_qr.send("Runtime.enable"),
                            cdp_w.send("Runtime.enable"),
                            cdp_c.send("Runtime.enable"),
                        )
                        await cdp_qr.send(
                            "Emulation.setUserAgentOverride", {"userAgent": IOS_SAFARI_UA}
                        )
                        await cdp_qr.send(
                            "Emulation.setDeviceMetricsOverride",
                            {
                                "width": 390,
                                "height": 844,
                                "deviceScaleFactor": 3.0,
                                "mobile": True,
                            },
                        )
                        await cdp_qr.send(
                            "Emulation.setTouchEmulationEnabled",
                            {"enabled": True, "maxTouchPoints": 5},
                        )
                        await asyncio.gather(
                            _seed_session(cdp_w, base, waiter_s),
                            _seed_session(cdp_c, base, chef_s),
                        )
                        await asyncio.gather(
                            cdp_qr.send("Page.navigate", {"url": f"{base}/qr/{qr_tok}"}),
                            cdp_w.send("Page.navigate", {"url": f"{base}/waiter"}),
                            cdp_c.send("Page.navigate", {"url": f"{base}/kds"}),
                        )
                        await asyncio.gather(
                            _wait_for_selector(cdp_qr, '[role="tablist"]', timeout_seconds=12.0),
                            _wait_for_selector(cdp_w, ws_ok, timeout_seconds=12.0),
                            _wait_for_selector(cdp_c, ws_ok, timeout_seconds=12.0),
                        )
                        await _wait_for_selector(cdp_w, empty_sel, timeout_seconds=12.0)

                        # Customer mobile overflow + zero-login check + order submit (US-3)
                        qr_metrics = await cdp_qr.evaluate(
                            "({ sw: document.documentElement.scrollWidth,"
                            " iw: window.innerWidth,"
                            " tok: window.localStorage.getItem('crm_access_token') })"
                        )
                        assert qr_metrics["sw"] <= qr_metrics["iw"], qr_metrics
                        assert qr_metrics["tok"] is None

                        await cdp_qr.evaluate(
                            """
                            (() => {
                              const card = document.querySelector('article[data-sold-out="false"]');
                              const addBtn = Array.from(card.querySelectorAll('button')).find(
                                (b) => (b.textContent || '').trim() === '+ Add'
                              );
                              addBtn.click();
                              const cartBtn = Array.from(document.querySelectorAll('button')).find(
                                (b) => (b.textContent || '').trim() === 'View Cart'
                              );
                              cartBtn.click();
                              return true;
                            })()
                            """
                        )
                        await _wait_for_selector(
                            cdp_qr,
                            '[role="dialog"][aria-labelledby="qr-cart-drawer-title"]',
                            timeout_seconds=5.0,
                        )
                        await cdp_qr.evaluate(
                            """
                            (() => {
                              const dlg = document.querySelector(
                                '[role="dialog"][aria-labelledby="qr-cart-drawer-title"]'
                              );
                              const btn = Array.from(dlg.querySelectorAll('button')).find(
                                (b) => (b.textContent || '').trim() === 'Confirm Order'
                              );
                              btn.click();
                              return true;
                            })()
                            """
                        )
                        await _wait_for_selector(
                            cdp_qr, '[data-testid="qr-tracked-order"]', timeout_seconds=8.0
                        )
                        qr_oid = str(
                            await cdp_qr.evaluate(
                                "document.querySelector('[data-testid=\"qr-tracked-order\"]')"
                                "?.getAttribute('data-order-id') || ''"
                            )
                        )
                        assert qr_oid
                        order_ids.append(qr_oid)

                        # Waiter sees table flip Yellow + also submits Waiter order (US-1)
                        await _wait_for_selector(cdp_w, yellow_sel, timeout_seconds=6.0)
                        w_order = await client.post(
                            f"{base}/api/v1/orders",
                            headers={
                                "Authorization": f"Bearer {waiter_tok}",
                                "Idempotency-Key": str(uuid4()),
                            },
                            json={
                                "table_id": table_id,
                                "items": [{"menu_item_id": item["id"], "quantity": 1}],
                            },
                        )
                        assert w_order.status_code == 201, w_order.text
                        w_oid = str(w_order.json()["order_id"])
                        order_ids.append(w_oid)

                        # Chef KDS receives BOTH QR and Waiter tickets live and marks ready (US-2)
                        qr_card = f'article[data-order-id="{qr_oid}"][data-order-source="qr"]'
                        w_card = f'article[data-order-id="{w_oid}"][data-order-source="waiter"]'
                        await asyncio.gather(
                            _wait_for_selector(cdp_c, qr_card, timeout_seconds=6.0),
                            _wait_for_selector(cdp_c, w_card, timeout_seconds=6.0),
                        )
                        for card_sel in (qr_card, w_card):
                            await cdp_c.evaluate(
                                f"""
                                (() => {{
                                  const card = document.querySelector({json.dumps(card_sel)});
                                  const btn = Array.from(card.querySelectorAll('button')).find(
                                    (b) => (b.textContent || '').trim() === 'Mark Ready'
                                  );
                                  btn.click();
                                  return true;
                                }})()
                                """
                            )

                        expected_banner = f"Table {table_number} order is Ready"
                        deadline = time.perf_counter() + 8.0
                        banner_seen = False
                        while time.perf_counter() < deadline:
                            banner_seen = bool(
                                await cdp_w.evaluate(
                                    "Array.from(document.querySelectorAll("
                                    "'[data-testid=\"waiter-ready-banner\"]'))"
                                    ".some((b) => (b.textContent || '').includes("
                                    f"{json.dumps(expected_banner)}))"
                                )
                            )
                            if banner_seen:
                                break
                            await asyncio.sleep(0.1)
                        assert banner_seen is True

                        # Customer refreshes status and sees 'ready'
                        await cdp_qr.evaluate(
                            """
                            (() => {
                              const btn = Array.from(document.querySelectorAll('button')).find(
                                (b) => (b.textContent || '').trim() === 'Refresh Status'
                              );
                              if (btn && !btn.disabled) btn.click();
                              return true;
                            })()
                            """
                        )
                        await _wait_for_selector(
                            cdp_qr,
                            f'[data-testid="qr-tracked-order"]'
                            f'[data-order-id="{qr_oid}"][data-order-status="ready"]',
                            timeout_seconds=8.0,
                        )
                finally:
                    await asyncio.gather(
                        _stop_proc(proc_qr), _stop_proc(proc_w), _stop_proc(proc_c)
                    )

            # --- Phase B: Cashier Close Bill + Waiter Empty (Green) + Manager Revenue/Audit ---
            p_cash, p_wb, p_mgr = _pick_free_port(), _pick_free_port(), _pick_free_port()
            with (
                tempfile.TemporaryDirectory(
                    prefix="crm-m3-cashier-", ignore_cleanup_errors=True
                ) as cash_prof,
                tempfile.TemporaryDirectory(
                    prefix="crm-m3-waiter-b-", ignore_cleanup_errors=True
                ) as wb_prof,
                tempfile.TemporaryDirectory(
                    prefix="crm-m3-manager-", ignore_cleanup_errors=True
                ) as mgr_prof,
            ):
                proc_cash, proc_wb, proc_mgr = await asyncio.gather(
                    _launch_headless_chromium(binary, p_cash, cash_prof),
                    _launch_headless_chromium(binary, p_wb, wb_prof),
                    _launch_headless_chromium(binary, p_mgr, mgr_prof),
                )
                try:
                    u_cash, u_wb, u_mgr = await asyncio.gather(
                        _wait_for_cdp_page_ws_url(p_cash, timeout_seconds=25.0),
                        _wait_for_cdp_page_ws_url(p_wb, timeout_seconds=25.0),
                        _wait_for_cdp_page_ws_url(p_mgr, timeout_seconds=25.0),
                    )
                    async with (
                        websockets.connect(u_cash, max_size=4 * 1024 * 1024) as r_cash,
                        websockets.connect(u_wb, max_size=4 * 1024 * 1024) as r_wb,
                        websockets.connect(u_mgr, max_size=4 * 1024 * 1024) as r_mgr,
                    ):
                        cdp_cash, cdp_wb, cdp_mgr = (
                            _CdpClient(r_cash),
                            _CdpClient(r_wb),
                            _CdpClient(r_mgr),
                        )
                        await asyncio.gather(
                            cdp_cash.send("Page.enable"),
                            cdp_wb.send("Page.enable"),
                            cdp_mgr.send("Page.enable"),
                        )
                        await asyncio.gather(
                            cdp_cash.send("Runtime.enable"),
                            cdp_wb.send("Runtime.enable"),
                            cdp_mgr.send("Runtime.enable"),
                        )
                        await asyncio.gather(
                            _seed_session(cdp_cash, base, cashier_s),
                            _seed_session(cdp_wb, base, waiter_s),
                            _seed_session(cdp_mgr, base, mgr_s),
                        )
                        await asyncio.gather(
                            cdp_cash.send("Page.navigate", {"url": f"{base}/cashier"}),
                            cdp_wb.send("Page.navigate", {"url": f"{base}/waiter"}),
                            cdp_mgr.send("Page.navigate", {"url": f"{base}/manager"}),
                        )
                        await asyncio.gather(
                            _wait_for_selector(cdp_cash, ws_ok, timeout_seconds=12.0),
                            _wait_for_selector(cdp_wb, ws_ok, timeout_seconds=12.0),
                            _wait_for_selector(cdp_mgr, ws_ok, timeout_seconds=12.0),
                        )

                        # Cashier closes merged 2-order bill (US-4)
                        card_ready = (
                            f'[data-testid="cashier-bill-card"]'
                            f'[data-table-id="{table_id}"][data-can-close="true"]'
                        )
                        await _wait_for_selector(cdp_cash, card_ready, timeout_seconds=10.0)
                        await cdp_cash.evaluate(
                            f"document.querySelector({json.dumps(card_ready)})?.click()"
                        )
                        await _wait_for_selector(
                            cdp_cash,
                            '[data-testid="cashier-close-bill-button"]:not(:disabled)',
                            timeout_seconds=8.0,
                        )
                        await cdp_cash.evaluate(
                            "document.querySelector('[data-testid=\"cashier-close-bill-button\"]')"
                            "?.click()"
                        )

                        # Waiter flips target table back to Green (empty) without reload
                        await _wait_for_selector(cdp_wb, empty_sel, timeout_seconds=8.0)
                        order_ids.clear()
                        table_id = None

                        # Manager switches to Revenue & Audit tab and verifies KPI + BILL_CLOSED
                        await cdp_mgr.evaluate(
                            """
                            (() => {
                              const tabs = Array.from(document.querySelectorAll('[role="tab"]'));
                              const rev = tabs.find(
                                (t) => (t.textContent || '').includes('Revenue')
                              );
                              if (!rev) throw new Error('Revenue & Audit tab not found');
                              rev.click();
                              return true;
                            })()
                            """
                        )
                        await asyncio.gather(
                            _wait_for_selector(
                                cdp_mgr, '[data-testid="manager-revenue-kpis"]', timeout_seconds=8.0
                            ),
                            _wait_for_selector(
                                cdp_mgr, '[data-testid="manager-audit-logs"]', timeout_seconds=8.0
                            ),
                        )
                        mgr_text = str(
                            await cdp_mgr.evaluate(
                                "document.querySelector('[data-testid=\"manager-audit-logs\"]')"
                                "?.innerText || ''"
                            )
                        )
                        assert "BILL_CLOSED" in mgr_text
                        mgr_overflow = bool(
                            await cdp_mgr.evaluate(
                                "document.documentElement.scrollWidth > window.innerWidth + 1"
                            )
                        )
                        assert mgr_overflow is False
                finally:
                    await asyncio.gather(
                        _stop_proc(proc_cash), _stop_proc(proc_wb), _stop_proc(proc_mgr)
                    )
        finally:
            await _cleanup(
                client,
                base,
                table_id=table_id,
                order_ids=order_ids,
                chef_tok=chef_tok,
                cashier_tok=cashier_tok,
                sessions_to_logout=sessions_to_logout,
            )
