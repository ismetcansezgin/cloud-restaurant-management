"""Day 18 live Scenario 1 E2E test: Mobile QR -> KDS ticket -> Waiter Table 5 Yellow.

Exercises the live Docker Compose stack behind Nginx TLS 1.3 (`https://localhost`):
1. Live TLS 1.3 + WSS Scenario 1:
   - Customer reads Table 5 QR menu & submits zero-login order (`source="qr"`) with note.
   - Chef KDS WSS receives `new_order` (`source="qr"`, `table_number=5`) in `< 1000 ms`.
   - Waiter `tables` WSS receives `table_status_changed` (`status="awaiting_order"`) `< 1000 ms`.
   - Chef transitions `preparing` -> `ready`; QR status endpoint tracks `ready`, Waiter receives
     `order_ready` `< 1000 ms`, and Cashier closing the bill emits `empty` on Table 5.
2. Real 3-browser mobile emulation CDP Scenario 1 (3 isolated headless Chromium processes):
   - Customer Mobile (`390x844`, iOS Safari UA, touch, zero `localStorage` auth tokens)
     opens `/qr/{table5_token}`, verifies zero overflow & sold-out guard, adds item, confirms.
   - Chef KDS (`1280x800`) displays `article[data-order-id][data-order-source="qr"]` live.
   - Waiter Tablet (`1024x768`) flips `[data-table-number="5"]` to `awaiting_order` (Yellow)
     without page reload.
   - Chef clicks `Mark Ready` -> ticket clears -> Waiter shows `"Table 5 order is Ready"` ->
     Customer Mobile refreshes status and displays `ready`.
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


def _to_wss_base_url(live_tls_base_url: str) -> str:
    parsed = urlparse(live_tls_base_url)
    if parsed.scheme != "https" or not parsed.netloc:
        pytest.skip(f"LIVE_TLS_BASE_URL must be HTTPS, got {live_tls_base_url!r}")
    return f"wss://{parsed.netloc}"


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


async def _ensure_table5_empty(
    client: httpx.AsyncClient,
    base_url: str,
    *,
    waiter_tok: str,
    chef_tok: str,
    cashier_tok: str,
) -> dict[str, Any]:
    snap = (
        await client.get(
            f"{base_url}/api/v1/orders/snapshot?channels=tables,kds",
            headers={"Authorization": f"Bearer {waiter_tok}"},
        )
    ).json()
    table5 = next((t for t in snap["tables"] if int(t["table_number"]) == 5), None)
    assert table5 is not None, "Expected seeded Table 5 on bistro-istanbul"
    table5_id = table5["id"]

    if table5["status"] != "empty" or int(table5.get("active_order_count", 0)) > 0:
        for order in snap.get("kds_orders", []):
            if order.get("table_id") == table5_id:
                await client.patch(
                    f"{base_url}/api/v1/orders/{order['order_id']}/ready",
                    headers={"Authorization": f"Bearer {chef_tok}"},
                )
        await client.post(
            f"{base_url}/api/v1/bills/close",
            headers={"Authorization": f"Bearer {cashier_tok}"},
            json={"table_id": table5_id, "payment_method": "cash"},
        )
    return table5


async def _cleanup_table5_and_sessions(
    client: httpx.AsyncClient,
    base_url: str,
    *,
    table5_id: str,
    order_id: str | None,
    chef_tok: str,
    cashier_tok: str,
    sessions_to_logout: list[tuple[str, str]],
) -> None:
    try:
        if order_id is not None:
            await client.patch(
                f"{base_url}/api/v1/orders/{order_id}/ready",
                headers={"Authorization": f"Bearer {chef_tok}"},
            )
        await client.post(
            f"{base_url}/api/v1/bills/close",
            headers={"Authorization": f"Bearer {cashier_tok}"},
            json={"table_id": table5_id, "payment_method": "cash"},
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


async def _recv_matching_event(
    ws: Any,
    *,
    event_name: str,
    match_key: str,
    match_value: Any,
    expected_status: str | None = None,
    timeout_seconds: float = 1.0,
) -> tuple[dict[str, Any], float]:
    start = time.perf_counter()
    deadline = start + timeout_seconds
    while True:
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            raise AssertionError(
                f"Timed out after {timeout_seconds:.2f}s waiting for {event_name} "
                f"({match_key}={match_value}, status={expected_status})"
            )
        raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
        parsed = json.loads(raw)
        if parsed.get("event") != event_name:
            continue
        if parsed.get(match_key) != match_value:
            continue
        if expected_status is not None and parsed.get("status") != expected_status:
            continue
        return parsed, (time.perf_counter() - start) * 1000.0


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


async def _seed_staff_session(cdp: _CdpClient, base_url: str, session: dict[str, Any]) -> None:
    await cdp.send("Page.navigate", {"url": f"{base_url}/login"})
    await _wait_for_selector(cdp, "form")
    await cdp.evaluate(
        f"""
        (() => {{
          window.localStorage.removeItem('crm_kds_audio_muted');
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
async def test_live_day18_scenario1_qr_to_kds_and_waiter_ws_table5(
    live_tls_base_url: str,
) -> None:
    """Verify live Scenario 1 over TLS 1.3 + WSS: QR Table 5 -> KDS + Waiter Yellow."""
    tls_ctx = _strict_tls13_context()
    base = live_tls_base_url.rstrip("/")
    wss_base = _to_wss_base_url(base)
    sessions_to_logout: list[tuple[str, str]] = []
    qr_order_id: str | None = None

    async with httpx.AsyncClient(verify=tls_ctx, timeout=15.0) as client:
        try:
            ready = await client.get(f"{base}/api/v1/orders/readyz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live TLS stack unreachable at {base}: {exc}")
        if ready.status_code != 200:
            pytest.skip("Live order-service is not ready.")

        mgr_sess = await _login(client, base, "manager@bistro.local", sessions_to_logout)
        waiter_sess = await _login(client, base, "waiter@bistro.local", sessions_to_logout)
        chef_sess = await _login(client, base, "chef@bistro.local", sessions_to_logout)
        cashier_sess = await _login(client, base, "cashier@bistro.local", sessions_to_logout)

        mgr_tok = mgr_sess["access_token"]
        waiter_tok = waiter_sess["access_token"]
        chef_tok = chef_sess["access_token"]
        cashier_tok = cashier_sess["access_token"]

        table5 = await _ensure_table5_empty(
            client, base, waiter_tok=waiter_tok, chef_tok=chef_tok, cashier_tok=cashier_tok
        )
        table5_id = table5["id"]

        try:
            t5_qr_res = await client.get(
                f"{base}/api/v1/tables/{table5_id}/qr-token",
                headers={"Authorization": f"Bearer {mgr_tok}"},
            )
            assert t5_qr_res.status_code == 200, t5_qr_res.text
            t5_token = t5_qr_res.json()["qr_token"]

            menu_res = await client.get(f"{base}/api/v1/qr/{t5_token}/menu")
            assert menu_res.status_code == 200, menu_res.text
            menu_body = menu_res.json()
            assert menu_body["table_number"] == 5
            in_stock = next(i for i in menu_body["items"] if not i["is_sold_out"])
            assert any(i["is_sold_out"] for i in menu_body["items"])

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
                assert (
                    json.loads(await asyncio.wait_for(ws_waiter.recv(), timeout=5.0))["type"]
                    == "connected"
                )

                qr_order_res = await client.post(
                    f"{base}/api/v1/qr/{t5_token}/orders",
                    headers={"Idempotency-Key": str(uuid4())},
                    json={
                        "items": [
                            {
                                "menu_item_id": in_stock["id"],
                                "quantity": 1,
                                "notes": "Az acılı",
                            }
                        ]
                    },
                )
                assert qr_order_res.status_code == 201, qr_order_res.text
                order_body = qr_order_res.json()
                qr_order_id = str(order_body["order_id"])
                assert order_body["source"] == "qr"
                assert order_body["message"] == "Your order has been sent to the kitchen"

                kds_ev, kds_ms = await _recv_matching_event(
                    ws_chef,
                    event_name="new_order",
                    match_key="order_id",
                    match_value=qr_order_id,
                    timeout_seconds=1.0,
                )
                assert kds_ms < 1000.0
                assert kds_ev["source"] == "qr"
                assert kds_ev["table_number"] == 5

                tbl_ev, tbl_ms = await _recv_matching_event(
                    ws_waiter,
                    event_name="table_status_changed",
                    match_key="table_number",
                    match_value=5,
                    expected_status="awaiting_order",
                    timeout_seconds=1.0,
                )
                assert tbl_ms < 1000.0
                assert tbl_ev["table_id"] == table5_id

                qr_status_pending = await client.get(
                    f"{base}/api/v1/qr/{t5_token}/orders/{qr_order_id}"
                )
                assert qr_status_pending.status_code == 200
                assert qr_status_pending.json()["status"] == "pending"

                assert (
                    await client.patch(
                        f"{base}/api/v1/orders/{qr_order_id}/preparing",
                        headers={"Authorization": f"Bearer {chef_tok}"},
                    )
                ).status_code == 200
                assert (
                    await client.patch(
                        f"{base}/api/v1/orders/{qr_order_id}/ready",
                        headers={"Authorization": f"Bearer {chef_tok}"},
                    )
                ).status_code == 200

                qr_status_ready = await client.get(
                    f"{base}/api/v1/qr/{t5_token}/orders/{qr_order_id}"
                )
                assert qr_status_ready.status_code == 200
                assert qr_status_ready.json()["status"] == "ready"

                _, ready_ms = await _recv_matching_event(
                    ws_waiter,
                    event_name="order_ready",
                    match_key="order_id",
                    match_value=qr_order_id,
                    timeout_seconds=1.0,
                )
                assert ready_ms < 1000.0

                close_res = await client.post(
                    f"{base}/api/v1/bills/close",
                    headers={"Authorization": f"Bearer {cashier_tok}"},
                    json={"table_id": table5_id, "payment_method": "card"},
                )
                assert close_res.status_code == 201, close_res.text
                qr_order_id = None

                _, empty_ms = await _recv_matching_event(
                    ws_waiter,
                    event_name="table_status_changed",
                    match_key="table_number",
                    match_value=5,
                    expected_status="empty",
                    timeout_seconds=1.0,
                )
                assert empty_ms < 1000.0
            finally:
                await ws_chef.close()
                await ws_waiter.close()
        finally:
            await _cleanup_table5_and_sessions(
                client,
                base,
                table5_id=table5_id,
                order_id=qr_order_id,
                chef_tok=chef_tok,
                cashier_tok=cashier_tok,
                sessions_to_logout=sessions_to_logout,
            )


@pytest.mark.asyncio
async def test_live_day18_scenario1_mobile_qr_browser_to_kds_and_waiter_table5_yellow_cdp(
    live_tls_base_url: str,
) -> None:
    """3-browser CDP Scenario 1: Mobile QR -> KDS QR ticket -> Waiter Table 5 Yellow."""
    binary = find_chromium_binary()
    if binary is None:
        pytest.skip("No headless Chrome/Chromium binary installed for Day 18 Scenario 1 CDP test.")

    tls_ctx = _strict_tls13_context()
    base = live_tls_base_url.rstrip("/")
    sessions_to_logout: list[tuple[str, str]] = []
    qr_order_id: str | None = None

    async with httpx.AsyncClient(verify=tls_ctx, timeout=15.0) as client:
        try:
            ready = await client.get(f"{base}/api/v1/orders/readyz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live TLS stack unreachable at {base}: {exc}")
        if ready.status_code != 200:
            pytest.skip("Live order-service is not ready.")

        mgr_sess = await _login(client, base, "manager@bistro.local", sessions_to_logout)
        waiter_sess = await _login(client, base, "waiter@bistro.local", sessions_to_logout)
        chef_sess = await _login(client, base, "chef@bistro.local", sessions_to_logout)
        cashier_sess = await _login(client, base, "cashier@bistro.local", sessions_to_logout)

        mgr_tok = mgr_sess["access_token"]
        waiter_tok = waiter_sess["access_token"]
        chef_tok = chef_sess["access_token"]
        cashier_tok = cashier_sess["access_token"]

        table5 = await _ensure_table5_empty(
            client, base, waiter_tok=waiter_tok, chef_tok=chef_tok, cashier_tok=cashier_tok
        )
        table5_id = table5["id"]

        t5_qr_res = await client.get(
            f"{base}/api/v1/tables/{table5_id}/qr-token",
            headers={"Authorization": f"Bearer {mgr_tok}"},
        )
        assert t5_qr_res.status_code == 200, t5_qr_res.text
        t5_token = t5_qr_res.json()["qr_token"]

        port_qr = _pick_free_port()
        port_chef = _pick_free_port()
        port_waiter = _pick_free_port()
        with (
            tempfile.TemporaryDirectory(
                prefix="crm-day18-qr-mobile-cdp-", ignore_cleanup_errors=True
            ) as qr_profile,
            tempfile.TemporaryDirectory(
                prefix="crm-day18-kds-cdp-", ignore_cleanup_errors=True
            ) as chef_profile,
            tempfile.TemporaryDirectory(
                prefix="crm-day18-waiter-cdp-", ignore_cleanup_errors=True
            ) as waiter_profile,
        ):
            proc_qr, proc_chef, proc_waiter = await asyncio.gather(
                _launch_headless_chromium(binary, port_qr, qr_profile),
                _launch_headless_chromium(binary, port_chef, chef_profile),
                _launch_headless_chromium(binary, port_waiter, waiter_profile),
            )
            try:
                ws_url_qr, ws_url_chef, ws_url_waiter = await asyncio.gather(
                    _wait_for_cdp_page_ws_url(port_qr, timeout_seconds=25.0),
                    _wait_for_cdp_page_ws_url(port_chef, timeout_seconds=25.0),
                    _wait_for_cdp_page_ws_url(port_waiter, timeout_seconds=25.0),
                )
                async with (
                    websockets.connect(ws_url_qr, max_size=4 * 1024 * 1024) as raw_qr,
                    websockets.connect(ws_url_chef, max_size=4 * 1024 * 1024) as raw_chef,
                    websockets.connect(ws_url_waiter, max_size=4 * 1024 * 1024) as raw_waiter,
                ):
                    cdp_qr = _CdpClient(raw_qr)
                    cdp_chef = _CdpClient(raw_chef)
                    cdp_waiter = _CdpClient(raw_waiter)

                    await asyncio.gather(
                        cdp_qr.send("Page.enable"),
                        cdp_chef.send("Page.enable"),
                        cdp_waiter.send("Page.enable"),
                    )
                    await asyncio.gather(
                        cdp_qr.send("Runtime.enable"),
                        cdp_chef.send("Runtime.enable"),
                        cdp_waiter.send("Runtime.enable"),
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
                    await cdp_chef.send(
                        "Emulation.setDeviceMetricsOverride",
                        {
                            "width": 1280,
                            "height": 800,
                            "deviceScaleFactor": 1.0,
                            "mobile": False,
                        },
                    )
                    await cdp_waiter.send(
                        "Emulation.setDeviceMetricsOverride",
                        {
                            "width": 1024,
                            "height": 768,
                            "deviceScaleFactor": 1.0,
                            "mobile": False,
                        },
                    )

                    await asyncio.gather(
                        _seed_staff_session(cdp_chef, base, chef_sess),
                        _seed_staff_session(cdp_waiter, base, waiter_sess),
                    )
                    await asyncio.gather(
                        cdp_qr.send("Page.navigate", {"url": f"{base}/qr/{t5_token}"}),
                        cdp_chef.send("Page.navigate", {"url": f"{base}/kds"}),
                        cdp_waiter.send("Page.navigate", {"url": f"{base}/waiter"}),
                    )

                    connected_sel = (
                        '[data-testid="ws-connection-badge"][data-ws-status="connected"]'
                    )
                    await asyncio.gather(
                        _wait_for_selector(cdp_qr, '[role="tablist"]', timeout_seconds=12.0),
                        _wait_for_selector(cdp_chef, connected_sel, timeout_seconds=12.0),
                        _wait_for_selector(cdp_waiter, connected_sel, timeout_seconds=12.0),
                    )
                    await _wait_for_selector(
                        cdp_waiter,
                        '[data-table-number="5"][data-table-status="empty"]',
                        timeout_seconds=12.0,
                    )

                    # Customer mobile checks: zero-login, zero overflow, sold-out guard
                    qr_checks = await cdp_qr.evaluate(
                        """
                        (() => {
                          const text = document.body.innerText || '';
                          const soldOutCards = Array.from(
                            document.querySelectorAll('article[data-sold-out="true"]')
                          );
                          const soldOutOk = soldOutCards.some((card) => {
                            const btn = card.querySelector('button');
                            return (
                              btn &&
                              btn.disabled &&
                              (card.innerText || '').includes('This item is currently sold out')
                            );
                          });
                          return {
                            scrollWidth: document.documentElement.scrollWidth,
                            innerWidth: window.innerWidth,
                            accessToken: window.localStorage.getItem('crm_access_token'),
                            hasRestaurant: text.includes('Bistro Istanbul'),
                            hasTable5: text.includes('Table 5'),
                            soldOutOk,
                          };
                        })()
                        """
                    )
                    assert qr_checks["scrollWidth"] <= qr_checks["innerWidth"], qr_checks
                    assert qr_checks["accessToken"] is None
                    assert qr_checks["hasRestaurant"] is True
                    assert qr_checks["hasTable5"] is True
                    assert qr_checks["soldOutOk"] is True

                    # Add first in-stock item, open cart drawer, confirm order
                    await cdp_qr.evaluate(
                        """
                        (() => {
                          const card = document.querySelector('article[data-sold-out="false"]');
                          if (!card) throw new Error('No in-stock menu item card found');
                          const addBtn = Array.from(card.querySelectorAll('button')).find((b) =>
                            (b.textContent || '').trim() === '+ Add'
                          );
                          if (!addBtn) throw new Error('+ Add button not found');
                          addBtn.click();
                          return true;
                        })()
                        """
                    )
                    await cdp_qr.evaluate(
                        """
                        (() => {
                          const cartBtn = Array.from(
                            document.querySelectorAll('button')
                          ).find((b) => (b.textContent || '').trim() === 'View Cart');
                          if (!cartBtn) throw new Error('View Cart button not found');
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
                          const dialog = document.querySelector(
                            '[role="dialog"][aria-labelledby="qr-cart-drawer-title"]'
                          );
                          const btn = Array.from(dialog.querySelectorAll('button')).find((b) =>
                            (b.textContent || '').trim() === 'Confirm Order'
                          );
                          if (!btn) throw new Error('Confirm Order button not found');
                          btn.click();
                          return true;
                        })()
                        """
                    )

                    await _wait_for_selector(
                        cdp_qr, '[data-testid="qr-tracked-order"]', timeout_seconds=8.0
                    )
                    qr_order_info = await cdp_qr.evaluate(
                        """
                        (() => {
                          const el = document.querySelector('[data-testid="qr-tracked-order"]');
                          return {
                            orderId: el ? el.getAttribute('data-order-id') : null,
                            status: el ? el.getAttribute('data-order-status') : null,
                            bodyText: document.body.innerText || '',
                          };
                        })()
                        """
                    )
                    qr_order_id = str(qr_order_info["orderId"])
                    assert qr_order_id and qr_order_id != "None"
                    assert qr_order_info["status"] == "pending"
                    assert "Your order has been sent to the kitchen" in qr_order_info["bodyText"]

                    # KDS ticket appears live with source="qr" and Table 5
                    kds_card_sel = f'article[data-order-id="{qr_order_id}"][data-order-source="qr"]'
                    await _wait_for_selector(cdp_chef, kds_card_sel, timeout_seconds=5.0)
                    kds_card_text = str(
                        await cdp_chef.evaluate(
                            f"document.querySelector({json.dumps(kds_card_sel)})?.innerText || ''"
                        )
                    )
                    assert "Table 5" in kds_card_text
                    assert "QR" in kds_card_text

                    # Waiter Table 5 turns Yellow (awaiting_order) without page reload
                    await _wait_for_selector(
                        cdp_waiter,
                        '[data-table-number="5"][data-table-status="awaiting_order"]',
                        timeout_seconds=5.0,
                    )

                    # Chef clicks Mark Ready -> ticket cleared, Waiter banner, QR status "ready"
                    await cdp_chef.evaluate(
                        f"""
                        (() => {{
                          const card = document.querySelector({json.dumps(kds_card_sel)});
                          const btn = Array.from(card.querySelectorAll('button')).find((b) =>
                            (b.textContent || '').trim() === 'Mark Ready'
                          );
                          if (!btn) throw new Error('Mark Ready button not found');
                          btn.click();
                          return true;
                        }})()
                        """
                    )

                    deadline = time.perf_counter() + 6.0
                    kds_cleared = False
                    waiter_ready = False
                    while time.perf_counter() < deadline:
                        if not kds_cleared:
                            kds_cleared = not bool(
                                await cdp_chef.evaluate(
                                    f"Boolean(document.querySelector({json.dumps(kds_card_sel)}))"
                                )
                            )
                        if not waiter_ready:
                            waiter_ready = bool(
                                await cdp_waiter.evaluate(
                                    "Array.from(document.querySelectorAll("
                                    "'[data-testid=\"waiter-ready-banner\"]'))"
                                    ".some((b) => (b.textContent || '').includes("
                                    "'Table 5 order is Ready'))"
                                )
                            )
                        if kds_cleared and waiter_ready:
                            break
                        await asyncio.sleep(0.08)

                    assert kds_cleared, "QR order ticket did not clear from /kds after Mark Ready"
                    assert waiter_ready, "Waiter did not receive 'Table 5 order is Ready' banner"

                    await cdp_qr.evaluate(
                        """
                        (() => {
                          const btn = Array.from(document.querySelectorAll('button')).find((b) =>
                            (b.textContent || '').trim() === 'Refresh Status'
                          );
                          if (btn && !btn.disabled) btn.click();
                          return true;
                        })()
                        """
                    )
                    ready_qr_sel = (
                        f'[data-testid="qr-tracked-order"]'
                        f'[data-order-id="{qr_order_id}"][data-order-status="ready"]'
                    )
                    await _wait_for_selector(cdp_qr, ready_qr_sel, timeout_seconds=8.0)
            finally:
                await asyncio.gather(
                    _stop_proc(proc_qr),
                    _stop_proc(proc_chef),
                    _stop_proc(proc_waiter),
                )
                await _cleanup_table5_and_sessions(
                    client,
                    base,
                    table5_id=table5_id,
                    order_id=qr_order_id,
                    chef_tok=chef_tok,
                    cashier_tok=cashier_tok,
                    sessions_to_logout=sessions_to_logout,
                )
