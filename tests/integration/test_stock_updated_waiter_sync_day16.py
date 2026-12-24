"""Day 16 integration tests confirming live `stock_updated` refreshes Waiter menu state.

Layer 1 (`seeded_isolated_db`):
    Exercises `menu-stock-service`, `order-service`, `StockWorker`, and `TenantRoomHub`
    (`realtime-gateway`) against an isolated Alembic-migrated PostgreSQL 16 database
    under the least-privilege `restaurant_app` (`NOSUPERUSER NOBYPASSRLS`) role.
    Confirms Manager `PATCH /api/v1/menu/{id}/stock`, Manager `is_available` toggles,
    order stock exhaustion via `StockWorker`, and `PATCH /api/v1/orders/{id}/cancel`
    all commit under RLS, invalidate `tenant:{id}:menu`, deliver canonical `stock_updated`
    events to Tenant A Waiters only, and serve fresh `GET /api/v1/menu` (`no-store`).

Layer 2 (`live_tls_base_url`):
    Runs against the live Docker Compose stack behind Nginx TLS 1.3 (`https://localhost`
    and `wss://localhost`) verifying `< 1 s` multi-tab Waiter `stock_updated` reception,
    RBAC/cross-tenant isolation, `StockWorker` depletion, `order-service` cancel restore,
    and optional headless Chromium CDP verification of the live Waiter Order Drawer DOM.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import ssl
import sys
import tempfile
import time
from pathlib import Path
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
from sqlalchemy import select
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, IsolatedTestDB
from tests.integration.test_concurrent_stock_and_rls import load_service_modules
from tests.unit.test_realtime_gateway_day09 import FakePubSubRedis
from tests.unit.test_stock_worker_day10 import _load_worker_module

from shared.models import MenuItem, RestaurantTable, Tenant, User, UserRole
from shared.redis_client import menu_cache_key
from shared.security import create_access_token

ROOT_DIR = Path(__file__).resolve().parents[2]


def _load_gateway_hub() -> Any:
    service_path = ROOT_DIR / "services" / "realtime-gateway"
    for name in [k for k in sys.modules if k == "app" or k.startswith("app.")]:
        sys.modules.pop(name, None)
    sys.path.insert(0, str(service_path))
    try:
        return importlib.import_module("app.hub")
    finally:
        if sys.path and sys.path[0] == str(service_path):
            sys.path.pop(0)


class _RecordingWebSocket:
    """Minimal WebSocket double capturing frames sent by `TenantRoomHub` on the test loop."""

    def __init__(self) -> None:
        self.frames: list[dict[str, Any]] = []
        self.closed = False

    async def send_json(self, payload: dict[str, Any]) -> None:
        self.frames.append(payload)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        del code, reason
        self.closed = True


async def _wait_for_frame(
    sock: _RecordingWebSocket,
    predicate: Any,
    *,
    timeout_seconds: float = 1.0,
) -> dict[str, Any]:
    deadline = time.perf_counter() + timeout_seconds
    seen = 0
    while time.perf_counter() < deadline:
        while seen < len(sock.frames):
            frame = sock.frames[seen]
            seen += 1
            if predicate(frame):
                return frame
        await asyncio.sleep(0.01)
    raise AssertionError(
        f"Timed out after {timeout_seconds:.2f}s waiting for hub frame; got {sock.frames}"
    )


async def _load_seeded_actors(
    isolated_db: IsolatedTestDB,
) -> tuple[dict[str, Tenant], dict[str, User]]:
    async with isolated_db.admin_session_factory() as session:
        tenants = (await session.execute(select(Tenant))).scalars().all()
        users = (await session.execute(select(User))).scalars().all()
    return {t.slug: t for t in tenants}, {u.email: u for u in users}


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


async def _recv_matching_ws_event(
    ws: Any,
    predicate: Any,
    *,
    timeout_seconds: float = 1.0,
) -> tuple[dict[str, Any], float]:
    t0 = time.perf_counter()
    deadline = t0 + timeout_seconds
    while True:
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            raise AssertionError(f"Timed out after {timeout_seconds:.2f}s waiting for WS event")
        raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
        msg = json.loads(raw)
        if msg.get("type") == "pong":
            continue
        if predicate(msg):
            return msg, time.perf_counter() - t0


async def _drain_ws_events(ws: Any, *, wait_seconds: float = 0.25) -> list[dict[str, Any]]:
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


def _stock_event_pred(
    *,
    tenant_id: str,
    menu_item_id: str,
    stock_qty: int,
    is_sold_out: bool,
) -> Any:
    def _matches(msg: dict[str, Any]) -> bool:
        return (
            msg.get("event") == "stock_updated"
            and msg.get("tenant_id") == tenant_id
            and msg.get("menu_item_id") == menu_item_id
            and msg.get("stock_qty") == stock_qty
            and msg.get("is_sold_out") is is_sold_out
        )

    return _matches


@pytest.mark.asyncio
async def test_isolated_db_stock_updated_waiter_sync(
    seeded_isolated_db: IsolatedTestDB,
) -> None:
    """Verify RLS DB commits, cache invalidation, StockWorker, and hub Waiter delivery."""
    tenants_by_slug, users_by_email = await _load_seeded_actors(seeded_isolated_db)
    bistro = tenants_by_slug["bistro-istanbul"]
    aegean = tenants_by_slug["aegean-kitchen"]

    bistro_waiter = users_by_email["waiter@bistro.local"]
    bistro_manager = users_by_email["manager@bistro.local"]
    aegean_waiter = users_by_email["waiter@aegean.local"]

    async with seeded_isolated_db.tenant_session(bistro.id) as session_a:
        table = (
            await session_a.execute(
                select(RestaurantTable)
                .where(RestaurantTable.status == "empty")
                .order_by(RestaurantTable.table_number.asc())
            )
        ).scalars().first()
        assert table is not None

    redis = FakePubSubRedis(healthy=True)
    hub_mod = _load_gateway_hub()
    menu_cfg, create_menu_app = load_service_modules(
        "menu-stock-service", "MenuStockServiceSettings"
    )
    order_cfg, create_order_app = load_service_modules("order-service", "OrderServiceSettings")
    worker_mod = _load_worker_module()

    menu_settings = menu_cfg(jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET)
    menu_app = create_menu_app(
        menu_settings,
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
    worker = worker_mod.StockWorker(seeded_isolated_db.app_session_factory, redis)

    hub = hub_mod.TenantRoomHub(redis, poll_timeout=0.01)
    await hub.start()

    waiter_sock_a = _RecordingWebSocket()
    waiter_sock_b = _RecordingWebSocket()
    await hub.register(
        hub_mod.ClientConnection(
            websocket=waiter_sock_a,
            tenant_id=str(bistro.id),
            user_id=str(bistro_waiter.id),
            role="waiter",
            channels=frozenset({"tables", "kds"}),
            client_id="iso-waiter-a",
        )
    )
    await hub.register(
        hub_mod.ClientConnection(
            websocket=waiter_sock_b,
            tenant_id=str(aegean.id),
            user_id=str(aegean_waiter.id),
            role="waiter",
            channels=frozenset({"tables", "kds"}),
            client_id="iso-waiter-b",
        )
    )

    def _hdrs(user: User, role: UserRole) -> dict[str, str]:
        token = create_access_token(
            user_id=user.id,
            tenant_id=user.tenant_id,
            role=role,
            settings=menu_settings,
        )
        return {"Authorization": f"Bearer {token}"}

    mgr_hdrs = _hdrs(bistro_manager, UserRole.MANAGER)
    waiter_hdrs = _hdrs(bistro_waiter, UserRole.WAITER)

    try:
        async with (
            AsyncClient(transport=ASGITransport(app=menu_app), base_url="http://menu") as menu_cli,
            AsyncClient(
                transport=ASGITransport(app=order_app), base_url="http://order"
            ) as order_cli,
        ):
            # Create dedicated item so seeded demo catalog counts remain intact elsewhere
            create_res = await menu_cli.post(
                "/api/v1/menu",
                headers=mgr_hdrs,
                json={
                    "name": "Day16 Sync Dish",
                    "category": "Main Course",
                    "price": "190.00",
                    "stock_qty": 2,
                    "is_available": True,
                },
            )
            assert create_res.status_code == 201, create_res.text
            item_id = create_res.json()["id"]

            # Warm Waiter menu cache and verify Cache-Control: no-store
            warm_res = await menu_cli.get("/api/v1/menu", headers=waiter_hdrs)
            assert warm_res.status_code == 200
            assert warm_res.headers.get("cache-control") == "no-store"
            assert menu_cache_key(bistro.id) in redis.store

            # 1. Manager PATCH /stock -> 0 emits stock_updated and clears cache
            s0 = await menu_cli.patch(
                f"/api/v1/menu/{item_id}/stock",
                headers=mgr_hdrs,
                json={"stock_qty": 0, "reason": "86 test"},
            )
            assert s0.status_code == 200
            assert menu_cache_key(bistro.id) not in redis.store
            await _wait_for_frame(
                waiter_sock_a,
                _stock_event_pred(
                    tenant_id=str(bistro.id),
                    menu_item_id=item_id,
                    stock_qty=0,
                    is_sold_out=True,
                ),
            )

            fresh_0 = await menu_cli.get("/api/v1/menu", headers=waiter_hdrs)
            assert fresh_0.status_code == 200
            item_row_0 = next(m for m in fresh_0.json()["items"] if m["id"] == item_id)
            assert item_row_0["stock_qty"] == 0 and item_row_0["is_sold_out"] is True

            # 2. Manager restocks to 2 -> sold_out clears
            s2 = await menu_cli.patch(
                f"/api/v1/menu/{item_id}/stock",
                headers=mgr_hdrs,
                json={"stock_qty": 2, "reason": "Restocked"},
            )
            assert s2.status_code == 200
            await _wait_for_frame(
                waiter_sock_a,
                _stock_event_pred(
                    tenant_id=str(bistro.id),
                    menu_item_id=item_id,
                    stock_qty=2,
                    is_sold_out=False,
                ),
            )

            # 3. Manager toggles is_available False -> True
            off_res = await menu_cli.patch(
                f"/api/v1/menu/{item_id}",
                headers=mgr_hdrs,
                json={"is_available": False},
            )
            assert off_res.status_code == 200
            await _wait_for_frame(
                waiter_sock_a,
                _stock_event_pred(
                    tenant_id=str(bistro.id),
                    menu_item_id=item_id,
                    stock_qty=2,
                    is_sold_out=True,
                ),
            )
            on_res = await menu_cli.patch(
                f"/api/v1/menu/{item_id}",
                headers=mgr_hdrs,
                json={"is_available": True},
            )
            assert on_res.status_code == 200
            await _wait_for_frame(
                waiter_sock_a,
                _stock_event_pred(
                    tenant_id=str(bistro.id),
                    menu_item_id=item_id,
                    stock_qty=2,
                    is_sold_out=False,
                ),
            )

            # 4. Waiter order exhausts 2 units -> StockWorker emits stock_updated(0, True)
            order_res = await order_cli.post(
                "/api/v1/orders",
                headers={**waiter_hdrs, "Idempotency-Key": str(uuid4())},
                json={
                    "table_id": str(table.id),
                    "items": [{"menu_item_id": item_id, "quantity": 2}],
                },
            )
            assert order_res.status_code == 201, order_res.text
            order_id = order_res.json()["order_id"]

            processed = await worker.pop_and_process_once()
            assert processed is True
            await _wait_for_frame(
                waiter_sock_a,
                _stock_event_pred(
                    tenant_id=str(bistro.id),
                    menu_item_id=item_id,
                    stock_qty=0,
                    is_sold_out=True,
                ),
            )

            # 5. Waiter cancels order -> stock restored to 2 & stock_updated(2, False) delivered
            cancel_res = await order_cli.patch(
                f"/api/v1/orders/{order_id}/cancel",
                headers=waiter_hdrs,
                json={"reason": "Guest cancelled"},
            )
            assert cancel_res.status_code == 200
            await _wait_for_frame(
                waiter_sock_a,
                _stock_event_pred(
                    tenant_id=str(bistro.id),
                    menu_item_id=item_id,
                    stock_qty=2,
                    is_sold_out=False,
                ),
            )

            # Zero cross-tenant leakage to Aegean Kitchen Waiter
            assert waiter_sock_b.frames == []

            # Ensure DB reflects restored stock under RLS
            async with seeded_isolated_db.tenant_session(bistro.id) as check_sess:
                db_item = (
                    await check_sess.execute(
                        select(MenuItem).where(MenuItem.id == UUID(item_id))
                    )
                ).scalar_one()
                assert db_item.stock_qty == 2
                assert db_item.is_available is True
    finally:
        await hub.stop()


@pytest.mark.asyncio
async def test_live_tls_stock_updated_waiter_menu_sync(live_tls_base_url: str) -> None:
    """Verify live `stock_updated` across Nginx TLS/WSS, StockWorker, and Waiter menu."""
    tls_ctx = _strict_tls13_context()
    wss_base = _to_wss_base_url(live_tls_base_url)
    password = os.getenv("SEED_DEFAULT_PASSWORD", DEFAULT_DEMO_PASSWORD)
    sessions_to_logout: list[tuple[str, str]] = []

    async with httpx.AsyncClient(verify=tls_ctx, timeout=15.0) as client:
        try:
            menu_ready = await client.get(f"{live_tls_base_url}/api/v1/menu/readyz")
            order_ready = await client.get(f"{live_tls_base_url}/api/v1/orders/readyz")
            ws_ready = await client.get(f"{live_tls_base_url}/ws/readyz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live TLS stack unreachable at {live_tls_base_url}: {exc}")
        if any(r.status_code != 200 for r in (menu_ready, order_ready, ws_ready)):
            pytest.skip("Live menu/order/ws services are not ready.")

        async def _login(tenant_slug: str, email: str) -> dict[str, Any]:
            resp = await client.post(
                f"{live_tls_base_url}/api/v1/auth/login",
                json={"tenant_slug": tenant_slug, "email": email, "password": password},
            )
            assert resp.status_code == 200, resp.text
            body = dict(resp.json())
            sessions_to_logout.append((body["access_token"], body["refresh_token"]))
            return body

        created_item_id: str | None = None
        open_order_id: str | None = None
        ws_sockets: list[Any] = []
        try:
            waiter_sess = await _login("bistro-istanbul", "waiter@bistro.local")
            mgr_sess = await _login("bistro-istanbul", "manager@bistro.local")
            cashier_sess = await _login("bistro-istanbul", "cashier@bistro.local")
            aegean_sess = await _login("aegean-kitchen", "waiter@aegean.local")

            waiter_tok = waiter_sess["access_token"]
            mgr_tok = mgr_sess["access_token"]
            cashier_tok = cashier_sess["access_token"]
            aegean_tok = aegean_sess["access_token"]
            bistro_tid = waiter_sess["user"]["tenant_id"]

            mgr_hdrs = {"Authorization": f"Bearer {mgr_tok}"}
            waiter_hdrs = {"Authorization": f"Bearer {waiter_tok}"}

            # Pick an empty table for order exhaustion + cancel check
            tables_res = await client.get(
                f"{live_tls_base_url}/api/v1/tables", headers=waiter_hdrs
            )
            assert tables_res.status_code == 200
            empty_table = next(
                (t for t in tables_res.json()["items"] if t["status"] == "empty"), None
            )
            assert empty_table is not None, "Expected at least one empty table in Bistro"

            # Create dedicated temporary menu item so seeded dishes are untouched
            create_res = await client.post(
                f"{live_tls_base_url}/api/v1/menu",
                headers=mgr_hdrs,
                json={
                    "name": f"Day16 Live Sync Test {uuid4().hex[:6]}",
                    "category": "Main Course",
                    "price": "175.00",
                    "stock_qty": 3,
                    "is_available": True,
                },
            )
            assert create_res.status_code == 201, create_res.text
            created_item_id = create_res.json()["id"]

            ws_w1 = await websockets.connect(
                f"{wss_base}/ws?token={waiter_tok}&channels=tables,kds&client_id=day16-w1",
                ssl=tls_ctx,
                origin="https://localhost",  # type: ignore[arg-type]
                open_timeout=10,
                ping_interval=None,
            )
            ws_w2 = await websockets.connect(
                f"{wss_base}/ws?token={waiter_tok}&channels=tables,kds&client_id=day16-w2",
                ssl=tls_ctx,
                origin="https://localhost",  # type: ignore[arg-type]
                open_timeout=10,
                ping_interval=None,
            )
            ws_cashier = await websockets.connect(
                f"{wss_base}/ws?token={cashier_tok}&channels=tables,kds",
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
            ws_sockets = [ws_w1, ws_w2, ws_cashier, ws_aegean]
            for sock in ws_sockets:
                hello = json.loads(await asyncio.wait_for(sock.recv(), timeout=5.0))
                assert hello["type"] == "connected"

            # 1. Manager PATCH /stock -> 0, then 2
            assert (
                await client.patch(
                    f"{live_tls_base_url}/api/v1/menu/{created_item_id}/stock",
                    headers=mgr_hdrs,
                    json={"stock_qty": 0, "reason": "Live Day 16 test 86"},
                )
            ).status_code == 200
            pred_0 = _stock_event_pred(
                tenant_id=bistro_tid,
                menu_item_id=created_item_id,
                stock_qty=0,
                is_sold_out=True,
            )
            (_, dt1), (_, dt2) = await asyncio.gather(
                _recv_matching_ws_event(ws_w1, pred_0, timeout_seconds=1.5),
                _recv_matching_ws_event(ws_w2, pred_0, timeout_seconds=1.5),
            )
            assert dt1 < 1.0 and dt2 < 1.0

            menu_after_0 = await client.get(
                f"{live_tls_base_url}/api/v1/menu", headers=waiter_hdrs
            )
            assert menu_after_0.status_code == 200
            assert menu_after_0.headers.get("cache-control") == "no-store"
            item_0 = next(
                m for m in menu_after_0.json()["items"] if m["id"] == created_item_id
            )
            assert item_0["is_sold_out"] is True and item_0["stock_qty"] == 0

            assert (
                await client.patch(
                    f"{live_tls_base_url}/api/v1/menu/{created_item_id}/stock",
                    headers=mgr_hdrs,
                    json={"stock_qty": 2, "reason": "Restocked"},
                )
            ).status_code == 200
            pred_2 = _stock_event_pred(
                tenant_id=bistro_tid,
                menu_item_id=created_item_id,
                stock_qty=2,
                is_sold_out=False,
            )
            await asyncio.gather(
                _recv_matching_ws_event(ws_w1, pred_2, timeout_seconds=1.5),
                _recv_matching_ws_event(ws_w2, pred_2, timeout_seconds=1.5),
            )

            # 2. Manager toggles is_available False -> True
            assert (
                await client.patch(
                    f"{live_tls_base_url}/api/v1/menu/{created_item_id}",
                    headers=mgr_hdrs,
                    json={"is_available": False},
                )
            ).status_code == 200
            pred_unavail = _stock_event_pred(
                tenant_id=bistro_tid,
                menu_item_id=created_item_id,
                stock_qty=2,
                is_sold_out=True,
            )
            await asyncio.gather(
                _recv_matching_ws_event(ws_w1, pred_unavail, timeout_seconds=1.5),
                _recv_matching_ws_event(ws_w2, pred_unavail, timeout_seconds=1.5),
            )

            assert (
                await client.patch(
                    f"{live_tls_base_url}/api/v1/menu/{created_item_id}",
                    headers=mgr_hdrs,
                    json={"is_available": True},
                )
            ).status_code == 200
            await asyncio.gather(
                _recv_matching_ws_event(ws_w1, pred_2, timeout_seconds=1.5),
                _recv_matching_ws_event(ws_w2, pred_2, timeout_seconds=1.5),
            )

            # 3. Waiter exhausts remaining 2 units -> live stock-worker publishes stock_updated
            order_res = await client.post(
                f"{live_tls_base_url}/api/v1/orders",
                headers={**waiter_hdrs, "Idempotency-Key": str(uuid4())},
                json={
                    "table_id": empty_table["id"],
                    "items": [{"menu_item_id": created_item_id, "quantity": 2}],
                },
            )
            assert order_res.status_code == 201, order_res.text
            open_order_id = order_res.json()["order_id"]

            await asyncio.gather(
                _recv_matching_ws_event(ws_w1, pred_0, timeout_seconds=2.5),
                _recv_matching_ws_event(ws_w2, pred_0, timeout_seconds=2.5),
            )

            # 4. Cancel order -> live order-service restores stock and emits stock_updated(2, False)
            cancel_res = await client.patch(
                f"{live_tls_base_url}/api/v1/orders/{open_order_id}/cancel",
                headers=waiter_hdrs,
                json={"reason": "Day 16 live cleanup"},
            )
            assert cancel_res.status_code == 200
            open_order_id = None
            await asyncio.gather(
                _recv_matching_ws_event(ws_w1, pred_2, timeout_seconds=1.5),
                _recv_matching_ws_event(ws_w2, pred_2, timeout_seconds=1.5),
            )

            # Cashier never receives stock_updated; Aegean Waiter receives 0 events
            cashier_events = await _drain_ws_events(ws_cashier, wait_seconds=0.25)
            assert all(ev.get("event") != "stock_updated" for ev in cashier_events)
            assert await _drain_ws_events(ws_aegean, wait_seconds=0.25) == []
        finally:
            if open_order_id is not None:
                await client.patch(
                    f"{live_tls_base_url}/api/v1/orders/{open_order_id}/cancel",
                    headers={"Authorization": f"Bearer {sessions_to_logout[0][0]}"},
                    json={"reason": "Test teardown"},
                )
            if created_item_id is not None and len(sessions_to_logout) >= 2:
                await client.patch(
                    f"{live_tls_base_url}/api/v1/menu/{created_item_id}",
                    headers={"Authorization": f"Bearer {sessions_to_logout[1][0]}"},
                    json={"is_available": False},
                )
                await client.patch(
                    f"{live_tls_base_url}/api/v1/menu/{created_item_id}/stock",
                    headers={"Authorization": f"Bearer {sessions_to_logout[1][0]}"},
                    json={"stock_qty": 0, "reason": "Test teardown"},
                )
            for sock in ws_sockets:
                await sock.close()
            for access_tok, refresh_tok in sessions_to_logout:
                await client.post(
                    f"{live_tls_base_url}/api/v1/auth/logout",
                    headers={"Authorization": f"Bearer {access_tok}"},
                    json={"refresh_token": refresh_tok},
                )


@pytest.mark.asyncio
async def test_live_day16_waiter_order_drawer_stock_updated_cdp(
    live_tls_base_url: str,
) -> None:
    """Verify open Waiter Order Drawer DOM updates live on `stock_updated` via Chromium CDP."""
    binary = find_chromium_binary()
    if binary is None:
        pytest.skip("No headless Chrome/Chromium binary installed for Day 16 CDP drawer test.")

    tls_ctx = _strict_tls13_context()
    normalized_base = live_tls_base_url.rstrip("/")
    password = os.getenv("SEED_DEFAULT_PASSWORD", DEFAULT_DEMO_PASSWORD)
    sessions_to_logout: list[tuple[str, str]] = []
    created_item_id: str | None = None

    async with httpx.AsyncClient(verify=tls_ctx, timeout=15.0) as client:
        try:
            menu_ready = await client.get(f"{normalized_base}/api/v1/menu/readyz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live TLS stack unreachable at {normalized_base}: {exc}")
        if menu_ready.status_code != 200:
            pytest.skip("Live menu-stock-service is not ready.")

        async def _login(email: str) -> dict[str, Any]:
            resp = await client.post(
                f"{normalized_base}/api/v1/auth/login",
                json={"tenant_slug": "bistro-istanbul", "email": email, "password": password},
            )
            assert resp.status_code == 200, resp.text
            body = dict(resp.json())
            sessions_to_logout.append((body["access_token"], body["refresh_token"]))
            return body

        waiter_session = await _login("waiter@bistro.local")
        mgr_session = await _login("manager@bistro.local")
        waiter_tok = waiter_session["access_token"]
        mgr_hdrs = {"Authorization": f"Bearer {mgr_session['access_token']}"}

        tables_res = await client.get(
            f"{normalized_base}/api/v1/tables",
            headers={"Authorization": f"Bearer {waiter_tok}"},
        )
        assert tables_res.status_code == 200
        table_id = tables_res.json()["items"][0]["id"]

        create_res = await client.post(
            f"{normalized_base}/api/v1/menu",
            headers=mgr_hdrs,
            json={
                "name": f"Day16 Drawer Live {uuid4().hex[:6]}",
                "category": "Main Course",
                "price": "165.00",
                "stock_qty": 4,
                "is_available": True,
            },
        )
        assert create_res.status_code == 201
        created_item_id = create_res.json()["id"]

        port = _pick_free_port()
        with tempfile.TemporaryDirectory(
            prefix="crm-day16-drawer-cdp-",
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

                    await cdp.send("Page.navigate", {"url": f"{normalized_base}/waiter"})
                    await _wait_for_selector(
                        cdp,
                        '[data-testid="ws-connection-badge"][data-ws-status="connected"]',
                        timeout_seconds=12.0,
                    )
                    await _wait_for_selector(
                        cdp, f'[data-table-id="{table_id}"]', timeout_seconds=12.0
                    )

                    # Open Waiter Order Drawer for the table
                    await cdp.evaluate(
                        f"""
                        (() => {{
                          const card = document.querySelector('[data-table-id="{table_id}"]');
                          const btns = card ? Array.from(card.querySelectorAll('button')) : [];
                          const orderBtn = btns.find(
                            (b) => /Take Order|Add Order/.test(b.textContent || '')
                          );
                          if (!orderBtn) return false;
                          orderBtn.click();
                          return true;
                        }})()
                        """
                    )
                    await _wait_for_selector(
                        cdp, '[data-testid="waiter-order-drawer"]', timeout_seconds=8.0
                    )
                    await _wait_for_selector(
                        cdp,
                        f'[data-menu-item-id="{created_item_id}"][data-sold-out="false"]',
                        timeout_seconds=8.0,
                    )

                    async def _wait_drawer_sold_out(expected: bool) -> None:
                        sel = (
                            f'[data-menu-item-id="{created_item_id}"]'
                            f'[data-sold-out="{"true" if expected else "false"}"]'
                        )
                        await _wait_for_selector(cdp, sel, timeout_seconds=4.0)
                        if expected:
                            has_msg = await cdp.evaluate(
                                f"""
                                (() => {{
                                  const el = document.querySelector(
                                    '[data-menu-item-id="{created_item_id}"]'
                                  );
                                  return Boolean(
                                    el && el.textContent &&
                                    el.textContent.includes('This item is currently sold out')
                                  );
                                }})()
                                """
                            )
                            assert has_msg is True

                    # Stock -> 0 updates open drawer DOM live without reload
                    assert (
                        await client.patch(
                            f"{normalized_base}/api/v1/menu/{created_item_id}/stock",
                            headers=mgr_hdrs,
                            json={"stock_qty": 0, "reason": "CDP sold-out"},
                        )
                    ).status_code == 200
                    await _wait_drawer_sold_out(True)

                    # Stock -> 4 restores item live in open drawer DOM
                    assert (
                        await client.patch(
                            f"{normalized_base}/api/v1/menu/{created_item_id}/stock",
                            headers=mgr_hdrs,
                            json={"stock_qty": 4, "reason": "CDP restock"},
                        )
                    ).status_code == 200
                    await _wait_drawer_sold_out(False)

                    # Availability False -> True also reflects live in open drawer DOM
                    assert (
                        await client.patch(
                            f"{normalized_base}/api/v1/menu/{created_item_id}",
                            headers=mgr_hdrs,
                            json={"is_available": False},
                        )
                    ).status_code == 200
                    await _wait_drawer_sold_out(True)

                    assert (
                        await client.patch(
                            f"{normalized_base}/api/v1/menu/{created_item_id}",
                            headers=mgr_hdrs,
                            json={"is_available": True},
                        )
                    ).status_code == 200
                    await _wait_drawer_sold_out(False)
            finally:
                if proc.returncode is None:
                    proc.terminate()
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=5.0)
                    except TimeoutError:
                        proc.kill()
                        await proc.wait()
                if created_item_id is not None:
                    await client.patch(
                        f"{normalized_base}/api/v1/menu/{created_item_id}",
                        headers=mgr_hdrs,
                        json={"is_available": False},
                    )
                    await client.patch(
                        f"{normalized_base}/api/v1/menu/{created_item_id}/stock",
                        headers=mgr_hdrs,
                        json={"stock_qty": 0, "reason": "CDP teardown"},
                    )
                for access_tok, refresh_tok in sessions_to_logout:
                    await client.post(
                        f"{normalized_base}/api/v1/auth/logout",
                        headers={"Authorization": f"Bearer {access_tok}"},
                        json={"refresh_token": refresh_tok},
                    )
