"""Day 17 integration tests verifying Chef role receives `403 Forbidden` on non-KDS endpoints.

Layer 1 (`seeded_isolated_db`):
    Mounts `auth-service`, `menu-stock-service`, `order-service`, and `billing-reports-service`
    against an isolated Alembic-migrated PostgreSQL 16 database under `restaurant_app` RLS.
    Exercises real seeded `chef@bistro.local` against all Waiter/Cashier/Manager endpoints,
    asserting `403 Forbidden` and zero DB side effects, plus `200 OK` on authorized KDS routes.

Layer 2 (`live_tls_base_url`):
    Runs against the live Docker Compose stack behind Nginx TLS 1.3 (`https://localhost`
    and `wss://localhost`), asserting `403` across all Waiter/Cashier/Manager REST routes,
    `4403`/HTTP `403` rejection on unauthorized Chef WebSocket `tables` channel requests,
    and `200 OK` on Chef KDS endpoints and `kds` WebSocket subscription.

Layer 2b (optional headless Chromium CDP):
    Seeds a live `chef@bistro.local` session on `https://localhost`, confirms navigating to
    `/waiter`, `/cashier`, and `/manager` redirects Chef back to `/kds` without rendering
    restricted portals, and verifies the live WebSocket badge connects on `/kds`.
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
from uuid import UUID, uuid4

import httpx
import pytest
import websockets
from httpx import ASGITransport, AsyncClient
from scripts.seed import DEFAULT_DEMO_PASSWORD
from scripts.verify_viewport_css import (
    _CdpClient,
    _pick_free_port,
    _wait_for_cdp_page_ws_url,
    _wait_for_selector,
    find_chromium_binary,
)
from sqlalchemy import func, select
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis, IsolatedTestDB
from tests.integration.test_concurrent_stock_and_rls import load_service_modules
from websockets.exceptions import ConnectionClosed, InvalidStatus

from shared.auth import CASHIER_ONLY_DETAIL
from shared.models import Bill, MenuItem, Order, RestaurantTable, Tenant, User, UserRole
from shared.security import create_access_token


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


def _build_chef_forbidden_calls(
    *,
    user_id: str,
    item_id: str,
    table_id: str,
    order_id: str,
    bill_id: str,
    base_headers: dict[str, str],
) -> list[tuple[str, str, str, dict[str, Any]]]:
    return [
        # auth-service (3)
        ("auth", "GET", "/api/v1/auth/users", {}),
        (
            "auth",
            "POST",
            "/api/v1/auth/users",
            {
                "json": {
                    "full_name": "Unauthorized Staff",
                    "email": f"chef-blocked-{uuid4().hex[:6]}@bistro.local",
                    "role": "waiter",
                    "password": "StrongPassword123!",
                }
            },
        ),
        ("auth", "DELETE", f"/api/v1/auth/users/{user_id}", {}),
        # menu-stock-service (10 calls covering 9 routes + csv export)
        (
            "menu",
            "POST",
            "/api/v1/menu",
            {
                "json": {
                    "name": "Chef Forbidden Dish",
                    "category": "Main Course",
                    "price": "120.00",
                    "stock_qty": 5,
                    "is_available": True,
                }
            },
        ),
        ("menu", "PATCH", f"/api/v1/menu/{item_id}", {"json": {"price": "99.00"}}),
        (
            "menu",
            "PATCH",
            f"/api/v1/menu/{item_id}/stock",
            {"json": {"stock_qty": 0, "reason": "Chef forbidden"}},
        ),
        ("menu", "GET", "/api/v1/tables", {}),
        (
            "menu",
            "POST",
            "/api/v1/tables",
            {"json": {"table_number": 99, "name": "Secret Table", "capacity": 4}},
        ),
        ("menu", "PATCH", f"/api/v1/tables/{table_id}", {"json": {"status": "occupied"}}),
        ("menu", "GET", f"/api/v1/tables/{table_id}/qr-token", {}),
        ("menu", "POST", f"/api/v1/tables/{table_id}/qr-token/rotate", {}),
        ("menu", "GET", "/api/v1/audit-logs?format=json", {}),
        ("menu", "GET", "/api/v1/audit-logs?format=csv", {}),
        # order-service (4)
        (
            "order",
            "POST",
            "/api/v1/orders",
            {
                "headers": {**base_headers, "Idempotency-Key": str(uuid4())},
                "json": {
                    "table_id": table_id,
                    "items": [{"menu_item_id": item_id, "quantity": 1}],
                },
            },
        ),
        (
            "order",
            "PATCH",
            f"/api/v1/orders/{order_id}/cancel",
            {"json": {"reason": "Chef cannot cancel"}},
        ),
        ("order", "GET", "/api/v1/orders/snapshot?channels=tables", {}),
        ("order", "GET", "/api/v1/orders/snapshot?channels=tables,kds", {}),
        # billing-reports-service (6)
        ("billing", "GET", "/api/v1/bills/active", {}),
        ("billing", "GET", "/api/v1/bills/history", {}),
        ("billing", "GET", f"/api/v1/bills/table/{table_id}", {}),
        (
            "billing",
            "POST",
            "/api/v1/bills/close",
            {"json": {"table_id": table_id, "payment_method": "card"}},
        ),
        ("billing", "GET", f"/api/v1/bills/{bill_id}", {}),
        ("billing", "GET", "/api/v1/reports/revenue?from=2026-12-01&to=2026-12-19", {}),
    ]


async def _load_seeded_actors(
    isolated_db: IsolatedTestDB,
) -> tuple[dict[str, Tenant], dict[str, User]]:
    async with isolated_db.admin_session_factory() as session:
        tenants = (await session.execute(select(Tenant))).scalars().all()
        users = (await session.execute(select(User))).scalars().all()
    return {t.slug: t for t in tenants}, {u.email: u for u in users}


@pytest.mark.asyncio
async def test_isolated_db_chef_rbac_403_and_kds_positive_controls(
    seeded_isolated_db: IsolatedTestDB,
) -> None:
    """Verify Chef gets 403 with zero DB mutations on PostgreSQL RLS stack."""
    tenants_by_slug, users_by_email = await _load_seeded_actors(seeded_isolated_db)
    bistro = tenants_by_slug["bistro-istanbul"]
    chef = users_by_email["chef@bistro.local"]
    waiter = users_by_email["waiter@bistro.local"]
    cashier = users_by_email["cashier@bistro.local"]

    async with seeded_isolated_db.tenant_session(bistro.id) as s_init:
        table = (
            await s_init.execute(
                select(RestaurantTable)
                .where(RestaurantTable.status == "empty")
                .order_by(RestaurantTable.table_number.asc())
            )
        ).scalars().first()
        menu_item = (
            await s_init.execute(
                select(MenuItem)
                .where(MenuItem.stock_qty >= 5, MenuItem.is_available.is_(True))
                .order_by(MenuItem.name.asc())
            )
        ).scalars().first()
        assert table is not None and menu_item is not None
        table_id = str(table.id)
        item_id = str(menu_item.id)
        orig_qr_version = table.qr_version
        orig_user_count = int((await s_init.execute(select(func.count(User.id)))).scalar_one())

    redis = InMemoryRedis(healthy=True)
    auth_cfg, create_auth_app = load_service_modules("auth-service", "AuthServiceSettings")
    menu_cfg, create_menu_app = load_service_modules(
        "menu-stock-service", "MenuStockServiceSettings"
    )
    order_cfg, create_order_app = load_service_modules("order-service", "OrderServiceSettings")
    billing_cfg, create_billing_app = load_service_modules(
        "billing-reports-service", "BillingReportsServiceSettings"
    )

    auth_settings = auth_cfg(jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET)
    auth_app = create_auth_app(
        auth_settings,
        redis_client=redis,
        db_engine=seeded_isolated_db.app_engine,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )
    menu_app = create_menu_app(
        menu_cfg(jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET),
        redis_client=redis,
        db_engine=seeded_isolated_db.app_engine,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )
    order_app = create_order_app(
        order_cfg(jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET),
        redis_client=redis,
        db_engine=seeded_isolated_db.app_engine,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )
    billing_app = create_billing_app(
        billing_cfg(jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET),
        redis_client=redis,
        db_engine=seeded_isolated_db.app_engine,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )

    def _hdrs(user: User, role: UserRole) -> dict[str, str]:
        token = create_access_token(
            user_id=user.id,
            tenant_id=user.tenant_id,
            role=role,
            settings=auth_settings,
        )
        return {
            "Authorization": f"Bearer {token}",
            "Origin": "https://localhost",
        }

    chef_hdrs = _hdrs(chef, UserRole.CHEF)
    waiter_hdrs = _hdrs(waiter, UserRole.WAITER)
    cashier_hdrs = _hdrs(cashier, UserRole.CASHIER)

    async with (
        AsyncClient(transport=ASGITransport(app=auth_app), base_url="http://auth") as auth_c,
        AsyncClient(transport=ASGITransport(app=menu_app), base_url="http://menu") as menu_c,
        AsyncClient(transport=ASGITransport(app=order_app), base_url="http://order") as order_c,
        AsyncClient(
            transport=ASGITransport(app=billing_app), base_url="http://billing"
        ) as bill_c,
    ):
        # Create one real order and one closed bill to get authentic entity IDs
        o1 = await order_c.post(
            "/api/v1/orders",
            headers={**waiter_hdrs, "Idempotency-Key": str(uuid4())},
            json={"table_id": table_id, "items": [{"menu_item_id": item_id, "quantity": 1}]},
        )
        assert o1.status_code == 201, o1.text
        closed_order_id = o1.json()["order_id"]

        assert (
            await order_c.patch(f"/api/v1/orders/{closed_order_id}/ready", headers=chef_hdrs)
        ).status_code == 200
        close_res = await bill_c.post(
            "/api/v1/bills/close",
            headers=cashier_hdrs,
            json={"table_id": table_id, "payment_method": "card"},
        )
        assert close_res.status_code == 201, close_res.text
        real_bill_id = close_res.json()["bill_id"]

        o2 = await order_c.post(
            "/api/v1/orders",
            headers={**waiter_hdrs, "Idempotency-Key": str(uuid4())},
            json={"table_id": table_id, "items": [{"menu_item_id": item_id, "quantity": 1}]},
        )
        assert o2.status_code == 201, o2.text
        active_order_id = o2.json()["order_id"]

        clients = {"auth": auth_c, "menu": menu_c, "order": order_c, "billing": bill_c}
        calls = _build_chef_forbidden_calls(
            user_id=str(waiter.id),
            item_id=item_id,
            table_id=table_id,
            order_id=active_order_id,
            bill_id=real_bill_id,
            base_headers=chef_hdrs,
        )
        for svc, method, path, kwargs in calls:
            req_kwargs = dict(kwargs)
            headers = req_kwargs.pop("headers", chef_hdrs)
            resp = await clients[svc].request(method, path, headers=headers, **req_kwargs)
            assert resp.status_code == 403, (
                f"Expected 403 for chef on {svc} {method} {path}, "
                f"got {resp.status_code}: {resp.text}"
            )
            body = resp.json()
            assert isinstance(body.get("detail"), str) and body["detail"].strip()
            if svc == "billing" and method == "POST" and path == "/api/v1/bills/close":
                assert body["detail"] == CASHIER_ONLY_DETAIL

        # Confirm zero DB side effects from blocked Chef calls
        async with seeded_isolated_db.tenant_session(bistro.id) as s_check:
            db_table = (
                await s_check.execute(
                    select(RestaurantTable).where(RestaurantTable.id == UUID(table_id))
                )
            ).scalar_one()
            db_item = (
                await s_check.execute(select(MenuItem).where(MenuItem.id == UUID(item_id)))
            ).scalar_one()
            db_order = (
                await s_check.execute(select(Order).where(Order.id == UUID(active_order_id)))
            ).scalar_one()
            bill_count = int((await s_check.execute(select(func.count(Bill.id)))).scalar_one())
            user_count = int((await s_check.execute(select(func.count(User.id)))).scalar_one())
            assert db_table.qr_version == orig_qr_version
            assert db_item.stock_qty == menu_item.stock_qty - 2
            assert db_order.status == "pending"
            assert bill_count == 1
            assert user_count == orig_user_count

        # Positive controls: Chef KDS & self-service routes work cleanly
        assert (await auth_c.get("/api/v1/auth/me", headers=chef_hdrs)).status_code == 200
        assert (await menu_c.get("/api/v1/menu", headers=chef_hdrs)).status_code == 200
        kds_res = await order_c.get("/api/v1/orders/kds", headers=chef_hdrs)
        assert kds_res.status_code == 200
        assert any(o["order_id"] == active_order_id for o in kds_res.json()["orders"])

        snap_res = await order_c.get("/api/v1/orders/snapshot?channels=kds", headers=chef_hdrs)
        assert snap_res.status_code == 200
        snap = snap_res.json()
        assert snap["channels"] == ["kds"]
        assert snap["tables"] == []
        assert snap["menu_items"] == []
        assert snap["ready_orders"] == []

        assert (
            await order_c.patch(f"/api/v1/orders/{active_order_id}/preparing", headers=chef_hdrs)
        ).status_code == 200
        assert (
            await order_c.patch(f"/api/v1/orders/{active_order_id}/ready", headers=chef_hdrs)
        ).status_code == 200


@pytest.mark.asyncio
async def test_live_tls_chef_rbac_403_and_ws_channels(live_tls_base_url: str) -> None:
    """Verify live Chef 403 matrix over Nginx TLS 1.3 and WSS `tables` rejection."""
    tls_ctx = _strict_tls13_context()
    wss_base = _to_wss_base_url(live_tls_base_url)
    password = os.getenv("SEED_DEFAULT_PASSWORD", DEFAULT_DEMO_PASSWORD)
    sessions_to_logout: list[tuple[str, str]] = []

    async with httpx.AsyncClient(verify=tls_ctx, timeout=15.0) as client:
        try:
            auth_ready = await client.get(f"{live_tls_base_url}/api/v1/auth/readyz")
            menu_ready = await client.get(f"{live_tls_base_url}/api/v1/menu/readyz")
            order_ready = await client.get(f"{live_tls_base_url}/api/v1/orders/readyz")
            bill_ready = await client.get(f"{live_tls_base_url}/api/v1/bills/readyz")
            ws_ready = await client.get(f"{live_tls_base_url}/ws/readyz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live TLS stack unreachable at {live_tls_base_url}: {exc}")
        if any(
            r.status_code != 200
            for r in (auth_ready, menu_ready, order_ready, bill_ready, ws_ready)
        ):
            pytest.skip("Not all live services are ready for Day 17 RBAC suite.")

        async def _login(email: str) -> dict[str, Any]:
            resp = await client.post(
                f"{live_tls_base_url}/api/v1/auth/login",
                json={"tenant_slug": "bistro-istanbul", "email": email, "password": password},
            )
            assert resp.status_code == 200, resp.text
            body = dict(resp.json())
            sessions_to_logout.append((body["access_token"], body["refresh_token"]))
            return body

        try:
            chef_sess = await _login("chef@bistro.local")
            mgr_sess = await _login("manager@bistro.local")

            chef_tok = chef_sess["access_token"]
            mgr_hdrs = {"Authorization": f"Bearer {mgr_sess['access_token']}"}
            chef_hdrs = {
                "Authorization": f"Bearer {chef_tok}",
                "Origin": "https://localhost",
            }

            tables = (
                await client.get(f"{live_tls_base_url}/api/v1/tables", headers=mgr_hdrs)
            ).json()["items"]
            menu_items = (
                await client.get(f"{live_tls_base_url}/api/v1/menu", headers=mgr_hdrs)
            ).json()["items"]
            users = (
                await client.get(f"{live_tls_base_url}/api/v1/auth/users", headers=mgr_hdrs)
            ).json()["items"]

            target_table_id = tables[0]["id"]
            target_item_id = menu_items[0]["id"]
            target_user_id = next(u["id"] for u in users if u["role"] == "waiter")

            calls = _build_chef_forbidden_calls(
                user_id=target_user_id,
                item_id=target_item_id,
                table_id=target_table_id,
                order_id=str(uuid4()),
                bill_id=str(uuid4()),
                base_headers=chef_hdrs,
            )
            for svc, method, path, kwargs in calls:
                req_kwargs = dict(kwargs)
                headers = req_kwargs.pop("headers", chef_hdrs)
                resp = await client.request(
                    method,
                    f"{live_tls_base_url}{path}",
                    headers=headers,
                    **req_kwargs,
                )
                assert resp.status_code == 403, (
                    f"Expected live 403 for chef on {svc} {method} {path}, "
                    f"got {resp.status_code}: {resp.text}"
                )
                body = resp.json()
                assert isinstance(body.get("detail"), str) and body["detail"].strip()
                if svc == "billing" and method == "POST" and path == "/api/v1/bills/close":
                    assert body["detail"] == CASHIER_ONLY_DETAIL

            # Positive REST controls
            assert (
                await client.get(f"{live_tls_base_url}/api/v1/auth/me", headers=chef_hdrs)
            ).status_code == 200
            assert (
                await client.get(f"{live_tls_base_url}/api/v1/menu", headers=chef_hdrs)
            ).status_code == 200
            assert (
                await client.get(f"{live_tls_base_url}/api/v1/orders/kds", headers=chef_hdrs)
            ).status_code == 200
            snap_res = await client.get(
                f"{live_tls_base_url}/api/v1/orders/snapshot?channels=kds",
                headers=chef_hdrs,
            )
            assert snap_res.status_code == 200
            assert snap_res.json()["channels"] == ["kds"]

            # Unauthorized WS channels rejected with 4403 / HTTP 403
            for forbidden_ch in ("tables", "kds,tables"):
                with pytest.raises((InvalidStatus, ConnectionClosed)) as exc_info:
                    async with websockets.connect(
                        f"{wss_base}/ws?token={chef_tok}&channels={forbidden_ch}",
                        ssl=tls_ctx,
                        origin="https://localhost",  # type: ignore[arg-type]
                        open_timeout=10,
                        ping_interval=None,
                    ) as bad_ws:
                        await asyncio.wait_for(bad_ws.recv(), timeout=5.0)
                if isinstance(exc_info.value, InvalidStatus):
                    assert exc_info.value.response.status_code == 403
                else:
                    assert (
                        exc_info.value.rcvd is not None
                        and exc_info.value.rcvd.code == 4403
                    )

            # Authorized KDS WS channel connects cleanly
            async with websockets.connect(
                f"{wss_base}/ws?token={chef_tok}&channels=kds",
                ssl=tls_ctx,
                origin="https://localhost",  # type: ignore[arg-type]
                open_timeout=10,
                ping_interval=None,
            ) as kds_ws:
                hello = json.loads(await asyncio.wait_for(kds_ws.recv(), timeout=5.0))
                assert hello["type"] == "connected"
                assert hello["channels"] == ["kds"]
        finally:
            for access_tok, refresh_tok in sessions_to_logout:
                await client.post(
                    f"{live_tls_base_url}/api/v1/auth/logout",
                    headers={"Authorization": f"Bearer {access_tok}"},
                    json={"refresh_token": refresh_tok},
                )


@pytest.mark.asyncio
async def test_live_day17_chef_browser_route_guard_cdp(live_tls_base_url: str) -> None:
    """Confirm headless Chromium redirects Chef away from /waiter, /cashier, and /manager."""
    binary = find_chromium_binary()
    if binary is None:
        pytest.skip("No headless Chrome/Chromium binary installed for Day 17 CDP guard test.")

    tls_ctx = _strict_tls13_context()
    normalized_base = live_tls_base_url.rstrip("/")
    password = os.getenv("SEED_DEFAULT_PASSWORD", DEFAULT_DEMO_PASSWORD)
    sessions_to_logout: list[tuple[str, str]] = []

    async with httpx.AsyncClient(verify=tls_ctx, timeout=15.0) as client:
        try:
            auth_ready = await client.get(f"{normalized_base}/api/v1/auth/readyz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live TLS stack unreachable at {normalized_base}: {exc}")
        if auth_ready.status_code != 200:
            pytest.skip("Live auth-service is not ready.")

        resp = await client.post(
            f"{normalized_base}/api/v1/auth/login",
            json={
                "tenant_slug": "bistro-istanbul",
                "email": "chef@bistro.local",
                "password": password,
            },
        )
        assert resp.status_code == 200, resp.text
        chef_session = dict(resp.json())
        sessions_to_logout.append(
            (chef_session["access_token"], chef_session["refresh_token"])
        )

        port = _pick_free_port()
        with tempfile.TemporaryDirectory(
            prefix="crm-day17-chef-cdp-",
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
                ws_url = await _wait_for_cdp_page_ws_url(port)
                async with websockets.connect(ws_url, max_size=4 * 1024 * 1024) as raw_ws:
                    cdp = _CdpClient(raw_ws)
                    await cdp.send("Page.enable")
                    await cdp.send("Runtime.enable")

                    await cdp.send("Page.navigate", {"url": f"{normalized_base}/login"})
                    await _wait_for_selector(cdp, "form")
                    await cdp.evaluate(
                        f"""
                        (() => {{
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

                    for blocked_path in ("/waiter", "/cashier", "/manager"):
                        await cdp.send(
                            "Page.navigate",
                            {"url": f"{normalized_base}{blocked_path}"},
                        )
                        deadline = time.perf_counter() + 8.0
                        current_path = ""
                        while time.perf_counter() < deadline:
                            current_path = str(await cdp.evaluate("window.location.pathname"))
                            if current_path == "/kds":
                                break
                            await asyncio.sleep(0.1)
                        assert current_path == "/kds", (
                            f"Chef visiting {blocked_path} was not redirected to /kds "
                            f"(ended at {current_path!r})"
                        )
                        has_waiter = bool(
                            await cdp.evaluate(
                                "Boolean(document.querySelector("
                                "'[data-testid=\"waiter-sync-toolbar\"],"
                                "[data-testid=\"waiter-table-detail\"]'))"
                            )
                        )
                        assert has_waiter is False

                    await _wait_for_selector(
                        cdp,
                        '[data-testid="ws-connection-badge"][data-ws-status="connected"]',
                        timeout_seconds=12.0,
                    )
            finally:
                if proc.returncode is None:
                    proc.terminate()
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=5.0)
                    except TimeoutError:
                        proc.kill()
                        await proc.wait()
                for access_tok, refresh_tok in sessions_to_logout:
                    await client.post(
                        f"{normalized_base}/api/v1/auth/logout",
                        headers={"Authorization": f"Bearer {access_tok}"},
                        json={"refresh_token": refresh_tok},
                    )
