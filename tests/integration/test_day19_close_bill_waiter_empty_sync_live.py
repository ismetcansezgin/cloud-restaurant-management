"""Day 19 live integration tests: Close Bill -> ALL Waiter tablets Empty (Green) live.

Exercises the live Docker Compose stack behind Nginx TLS 1.3 (`https://localhost`):
1. Live TLS 1.3 + WSS multi-waiter fan-out:
   - Opens 2 Bistro Waiter WSS (`channels=tables`), 1 Aegean Waiter WSS (`channels=tables`),
     and 1 Bistro Chef WSS (`channels=kds`).
   - Alt Flow A (`409 Conflict`): closing while order is `pending` emits zero `empty` events.
   - Main Flow (`201 Created`): Chef marks `ready`, Cashier closes bill (`card`) -> BOTH
     Bistro Waiter WSS clients receive `table_status_changed` (`status="empty"`) in `< 1 s`;
     Aegean Waiter and Bistro Chef receive zero `table_status_changed` events.
2. Live 3-browser CDP Scenario 2 (3 isolated headless Chromium processes):
   - Cashier (`/cashier`), Waiter Tablet 1 (`/waiter`), Waiter Tablet 2 (`/waiter`).
   - Waiter order turns target table Yellow (`awaiting_order`) on both Waiter tablets.
   - Alt Flow A in Cashier UI: check card shows `data-can-close="false"`, Close Bill disabled,
     and unready-order warning banner visible.
   - Chef marks order `ready` -> Cashier UI refreshes live via WS to `data-can-close="true"`.
   - Cashier clicks Close Bill -> BOTH Waiter Tablet 1 AND Waiter Tablet 2 flip the table to
     `data-table-status="empty"` (Green) live without page reload!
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
        (m for m in snap["menu_items"] if not m["is_sold_out"] and m["stock_qty"] >= 2),
        None,
    )
    assert table is not None, "Expected an empty Bistro table for Day 19 test"
    assert item is not None, "Expected an in-stock Bistro menu item for Day 19 test"
    return table, item


async def _cleanup_all(
    client: httpx.AsyncClient,
    base_url: str,
    *,
    table_id: str | None,
    order_id: str | None,
    chef_tok: str,
    cashier_tok: str,
    sessions_to_logout: list[tuple[str, str]],
) -> None:
    if table_id is not None:
        try:
            if order_id is not None:
                await client.patch(
                    f"{base_url}/api/v1/orders/{order_id}/ready",
                    headers={"Authorization": f"Bearer {chef_tok}"},
                )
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


async def _recv_table_status(
    ws: Any,
    *,
    table_id: str,
    expected_status: str,
    timeout_seconds: float = 1.0,
) -> tuple[dict[str, Any], float]:
    start = time.perf_counter()
    deadline = start + timeout_seconds
    while True:
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            raise AssertionError(
                f"Timed out after {timeout_seconds:.2f}s waiting for "
                f"table_status_changed ({table_id} -> {expected_status})"
            )
        frame = json.loads(await asyncio.wait_for(ws.recv(), timeout=remaining))
        if (
            frame.get("event") == "table_status_changed"
            and frame.get("table_id") == table_id
            and frame.get("status") == expected_status
        ):
            return frame, (time.perf_counter() - start) * 1000.0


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
async def test_live_day19_close_bill_broadcasts_empty_to_multi_waiter_ws_under_1s(
    live_tls_base_url: str,
) -> None:
    """Close Bill broadcasts `table_status_changed` (empty) to both Bistro Waiter WS < 1 s."""
    tls_ctx = _strict_tls13_context()
    base = live_tls_base_url.rstrip("/")
    wss_base = _to_wss_base_url(base)
    sessions_to_logout: list[tuple[str, str]] = []
    table_id: str | None = None
    order_id: str | None = None

    async with httpx.AsyncClient(verify=tls_ctx, timeout=15.0) as client:
        try:
            ready = await client.get(f"{base}/api/v1/bills/readyz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live TLS stack unreachable at {base}: {exc}")
        if ready.status_code != 200:
            pytest.skip("Live billing-reports-service is not ready.")

        waiter_s = await _login(
            client, base, "bistro-istanbul", "waiter@bistro.local", sessions_to_logout
        )
        chef_s = await _login(
            client, base, "bistro-istanbul", "chef@bistro.local", sessions_to_logout
        )
        cashier_s = await _login(
            client, base, "bistro-istanbul", "cashier@bistro.local", sessions_to_logout
        )
        aegean_waiter_s = await _login(
            client, base, "aegean-kitchen", "waiter@aegean.local", sessions_to_logout
        )

        waiter_tok = waiter_s["access_token"]
        chef_tok = chef_s["access_token"]
        cashier_tok = cashier_s["access_token"]
        aegean_tok = aegean_waiter_s["access_token"]

        try:
            table, item = await _pick_empty_table_and_item(client, base, waiter_tok)
            table_id = table["id"]

            ws_w1 = await websockets.connect(
                f"{wss_base}/ws?token={waiter_tok}&channels=tables",
                ssl=tls_ctx,
                origin="https://localhost",  # type: ignore[arg-type]
                open_timeout=10,
                ping_interval=None,
            )
            ws_w2 = await websockets.connect(
                f"{wss_base}/ws?token={waiter_tok}&channels=tables",
                ssl=tls_ctx,
                origin="https://localhost",  # type: ignore[arg-type]
                open_timeout=10,
                ping_interval=None,
            )
            ws_aegean = await websockets.connect(
                f"{wss_base}/ws?token={aegean_tok}&channels=tables",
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
                for ws in (ws_w1, ws_w2, ws_aegean, ws_chef):
                    hello = json.loads(await asyncio.wait_for(ws.recv(), timeout=5.0))
                    assert hello["type"] == "connected"

                order_res = await client.post(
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
                assert order_res.status_code == 201, order_res.text
                order_id = order_res.json()["order_id"]

                # Alt Flow A: pending order blocks close with 409 and emits no empty event
                blocked = await client.post(
                    f"{base}/api/v1/bills/close",
                    headers={"Authorization": f"Bearer {cashier_tok}"},
                    json={"table_id": table_id, "payment_method": "card"},
                )
                assert blocked.status_code == 409, blocked.text
                assert len(blocked.json()["blocking_orders"]) == 1
                w1_pre = await _drain_events_until_pong(ws_w1)
                w2_pre = await _drain_events_until_pong(ws_w2)
                for pre in (w1_pre, w2_pre):
                    assert all(
                        not (
                            e.get("event") == "table_status_changed"
                            and e.get("table_id") == table_id
                            and e.get("status") == "empty"
                        )
                        for e in pre
                    )

                # Clear any prior events on isolated watchers before closing bill
                await _drain_events_until_pong(ws_aegean)
                await _drain_events_until_pong(ws_chef)

                assert (
                    await client.patch(
                        f"{base}/api/v1/orders/{order_id}/ready",
                        headers={"Authorization": f"Bearer {chef_tok}"},
                    )
                ).status_code == 200
                await _drain_events_until_pong(ws_chef)

                close_res = await client.post(
                    f"{base}/api/v1/bills/close",
                    headers={"Authorization": f"Bearer {cashier_tok}"},
                    json={"table_id": table_id, "payment_method": "card"},
                )
                assert close_res.status_code == 201, close_res.text
                order_id = None

                (_, ms1), (_, ms2) = await asyncio.gather(
                    _recv_table_status(
                        ws_w1, table_id=table_id, expected_status="empty", timeout_seconds=1.0
                    ),
                    _recv_table_status(
                        ws_w2, table_id=table_id, expected_status="empty", timeout_seconds=1.0
                    ),
                )
                assert ms1 < 1000.0
                assert ms2 < 1000.0

                aegean_events = await _drain_events_until_pong(ws_aegean)
                chef_events = await _drain_events_until_pong(ws_chef)
                assert all(e.get("event") != "table_status_changed" for e in aegean_events)
                assert all(e.get("event") != "table_status_changed" for e in chef_events)
                table_id = None
            finally:
                await asyncio.gather(
                    ws_w1.close(),
                    ws_w2.close(),
                    ws_aegean.close(),
                    ws_chef.close(),
                )
        finally:
            await _cleanup_all(
                client,
                base,
                table_id=table_id,
                order_id=order_id,
                chef_tok=chef_tok,
                cashier_tok=cashier_tok,
                sessions_to_logout=sessions_to_logout,
            )


@pytest.mark.asyncio
async def test_live_day19_cashier_ui_close_bill_turns_all_waiter_tablets_green_empty_cdp(
    live_tls_base_url: str,
) -> None:
    """3-browser CDP Scenario 2: Cashier Close Bill turns BOTH Waiter tablets Green (Empty)."""
    binary = find_chromium_binary()
    if binary is None:
        pytest.skip("No headless Chrome/Chromium binary installed for Day 19 CDP test.")

    tls_ctx = _strict_tls13_context()
    base = live_tls_base_url.rstrip("/")
    sessions_to_logout: list[tuple[str, str]] = []
    table_id: str | None = None
    order_id: str | None = None

    async with httpx.AsyncClient(verify=tls_ctx, timeout=15.0) as client:
        try:
            ready = await client.get(f"{base}/api/v1/bills/readyz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live TLS stack unreachable at {base}: {exc}")
        if ready.status_code != 200:
            pytest.skip("Live billing-reports-service is not ready.")

        waiter_s = await _login(
            client, base, "bistro-istanbul", "waiter@bistro.local", sessions_to_logout
        )
        chef_s = await _login(
            client, base, "bistro-istanbul", "chef@bistro.local", sessions_to_logout
        )
        cashier_s = await _login(
            client, base, "bistro-istanbul", "cashier@bistro.local", sessions_to_logout
        )
        waiter_tok = waiter_s["access_token"]
        chef_tok = chef_s["access_token"]
        cashier_tok = cashier_s["access_token"]

        table, item = await _pick_empty_table_and_item(client, base, waiter_tok)
        table_id = table["id"]

        port_cashier = _pick_free_port()
        port_w1 = _pick_free_port()
        port_w2 = _pick_free_port()
        with (
            tempfile.TemporaryDirectory(
                prefix="crm-day19-cashier-cdp-", ignore_cleanup_errors=True
            ) as cashier_prof,
            tempfile.TemporaryDirectory(
                prefix="crm-day19-waiter1-cdp-", ignore_cleanup_errors=True
            ) as w1_prof,
            tempfile.TemporaryDirectory(
                prefix="crm-day19-waiter2-cdp-", ignore_cleanup_errors=True
            ) as w2_prof,
        ):
            proc_c, proc_w1, proc_w2 = await asyncio.gather(
                _launch_headless_chromium(binary, port_cashier, cashier_prof),
                _launch_headless_chromium(binary, port_w1, w1_prof),
                _launch_headless_chromium(binary, port_w2, w2_prof),
            )
            try:
                ws_c, ws_w1, ws_w2 = await asyncio.gather(
                    _wait_for_cdp_page_ws_url(port_cashier, timeout_seconds=25.0),
                    _wait_for_cdp_page_ws_url(port_w1, timeout_seconds=25.0),
                    _wait_for_cdp_page_ws_url(port_w2, timeout_seconds=25.0),
                )
                async with (
                    websockets.connect(ws_c, max_size=4 * 1024 * 1024) as raw_c,
                    websockets.connect(ws_w1, max_size=4 * 1024 * 1024) as raw_w1,
                    websockets.connect(ws_w2, max_size=4 * 1024 * 1024) as raw_w2,
                ):
                    cdp_c = _CdpClient(raw_c)
                    cdp_w1 = _CdpClient(raw_w1)
                    cdp_w2 = _CdpClient(raw_w2)

                    await asyncio.gather(
                        cdp_c.send("Page.enable"),
                        cdp_w1.send("Page.enable"),
                        cdp_w2.send("Page.enable"),
                    )
                    await asyncio.gather(
                        cdp_c.send("Runtime.enable"),
                        cdp_w1.send("Runtime.enable"),
                        cdp_w2.send("Runtime.enable"),
                    )
                    await asyncio.gather(
                        _seed_session(cdp_c, base, cashier_s),
                        _seed_session(cdp_w1, base, waiter_s),
                        _seed_session(cdp_w2, base, waiter_s),
                    )
                    await asyncio.gather(
                        cdp_c.send("Page.navigate", {"url": f"{base}/cashier"}),
                        cdp_w1.send("Page.navigate", {"url": f"{base}/waiter"}),
                        cdp_w2.send("Page.navigate", {"url": f"{base}/waiter"}),
                    )

                    ws_ok = '[data-testid="ws-connection-badge"][data-ws-status="connected"]'
                    empty_sel = f'[data-table-id="{table_id}"][data-table-status="empty"]'
                    await asyncio.gather(
                        _wait_for_selector(cdp_c, ws_ok, timeout_seconds=12.0),
                        _wait_for_selector(cdp_w1, ws_ok, timeout_seconds=12.0),
                        _wait_for_selector(cdp_w2, ws_ok, timeout_seconds=12.0),
                    )
                    await asyncio.gather(
                        _wait_for_selector(cdp_w1, empty_sel, timeout_seconds=12.0),
                        _wait_for_selector(cdp_w2, empty_sel, timeout_seconds=12.0),
                    )

                    # Place pending order -> both Waiter tablets turn Yellow (awaiting_order)
                    order_res = await client.post(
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
                    assert order_res.status_code == 201, order_res.text
                    order_id = order_res.json()["order_id"]

                    yellow_sel = f'[data-table-id="{table_id}"][data-table-status="awaiting_order"]'
                    await asyncio.gather(
                        _wait_for_selector(cdp_w1, yellow_sel, timeout_seconds=6.0),
                        _wait_for_selector(cdp_w2, yellow_sel, timeout_seconds=6.0),
                    )

                    # Alt Flow A in Cashier UI: card blocked, warning visible, button disabled
                    card_blocked_sel = (
                        f'[data-testid="cashier-bill-card"]'
                        f'[data-table-id="{table_id}"][data-can-close="false"]'
                    )
                    await _wait_for_selector(cdp_c, card_blocked_sel, timeout_seconds=8.0)
                    await cdp_c.evaluate(
                        f"document.querySelector({json.dumps(card_blocked_sel)})?.click()"
                    )
                    await _wait_for_selector(
                        cdp_c, '[data-testid="cashier-unready-warning"]', timeout_seconds=6.0
                    )
                    close_disabled = bool(
                        await cdp_c.evaluate(
                            "Boolean(document.querySelector("
                            "'[data-testid=\"cashier-close-bill-button\"]')?.disabled)"
                        )
                    )
                    assert close_disabled is True

                    # Chef marks order ready -> Cashier UI refreshes live to can_close=true
                    assert (
                        await client.patch(
                            f"{base}/api/v1/orders/{order_id}/ready",
                            headers={"Authorization": f"Bearer {chef_tok}"},
                        )
                    ).status_code == 200

                    card_ready_sel = (
                        f'[data-testid="cashier-bill-card"]'
                        f'[data-table-id="{table_id}"][data-can-close="true"]'
                    )
                    await _wait_for_selector(cdp_c, card_ready_sel, timeout_seconds=8.0)
                    await _wait_for_selector(
                        cdp_c,
                        '[data-testid="cashier-close-bill-button"]:not(:disabled)',
                        timeout_seconds=8.0,
                    )

                    # Click Close Bill -> BOTH Waiter tablets flip to Empty (Green) without reload
                    t_close = time.perf_counter()
                    await cdp_c.evaluate(
                        "document.querySelector('[data-testid=\"cashier-close-bill-button\"]')"
                        "?.click()"
                    )
                    await asyncio.gather(
                        _wait_for_selector(cdp_w1, empty_sel, timeout_seconds=6.0),
                        _wait_for_selector(cdp_w2, empty_sel, timeout_seconds=6.0),
                    )
                    elapsed_ms = (time.perf_counter() - t_close) * 1000.0
                    assert elapsed_ms < 6000.0

                    # Confirm bill card removed from Cashier active checks list
                    deadline = time.perf_counter() + 5.0
                    card_removed = False
                    any_card_sel = (
                        f'[data-testid="cashier-bill-card"][data-table-id="{table_id}"]'
                    )
                    while time.perf_counter() < deadline:
                        still_there = bool(
                            await cdp_c.evaluate(
                                f"Boolean(document.querySelector({json.dumps(any_card_sel)}))"
                            )
                        )
                        if not still_there:
                            card_removed = True
                            break
                        await asyncio.sleep(0.1)
                    assert card_removed is True
                    order_id = None
                    table_id = None
            finally:
                await asyncio.gather(
                    _stop_proc(proc_c),
                    _stop_proc(proc_w1),
                    _stop_proc(proc_w2),
                )
                await _cleanup_all(
                    client,
                    base,
                    table_id=table_id,
                    order_id=order_id,
                    chef_tok=chef_tok,
                    cashier_tok=cashier_tok,
                    sessions_to_logout=sessions_to_logout,
                )
