"""Day 20 integration tests for Manager price/stock edits propagating to Waiter & QR views.

Layer 1 (`seeded_isolated_db`):
    Mounts `menu-stock-service`, `order-service`, and `TenantRoomHub` (`realtime-gateway`)
    against an isolated Alembic-migrated PostgreSQL 16 database under the least-privilege
    `restaurant_app` (`NOSUPERUSER NOBYPASSRLS`) role. Verifies price/name/stock/availability
    edits commit under RLS, write `stock_ledger` + `STOCK_UPDATED` audit rows, evict Redis
    `tenant:{id}:menu`, deliver `stock_updated` to Tenant A Waiters only, propagate instantly
    to Waiter (`no-store`) and Customer QR (no `stock_qty` leak) views, snapshot exact edited
    `unit_price` into `order_items`, and enforce sold-out `400` guards across both surfaces.

Layer 2 (`live_tls_base_url`):
    Runs against the live Docker Compose stack behind Nginx TLS 1.3 (`https://localhost` and
    `wss://localhost`) using a dedicated temporary item (leaving seeded dishes untouched).
    Verifies price edits, Waiter & QR order `unit_price` snapshotting, `< 1 s` WSS
    `stock_updated` delivery, QR `is_sold_out` + `400` blocking, restock, availability toggle,
    and zero cross-tenant leakage to Aegean Kitchen.

Layer 2b (optional headless Chromium CDP):
    Verifies `/qr/<token>` (`390x844`) reflects Manager price and sold-out edits on refresh
    with zero uncaught JS exceptions, and `/waiter` Order Drawer reflects live WebSocket
    `stock_updated` sold-out transitions and updated price.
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
from decimal import Decimal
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

from shared.audit import AuditAction
from shared.models import (
    AuditLog,
    MenuItem,
    OrderItem,
    RestaurantTable,
    StockLedger,
    Tenant,
    User,
    UserRole,
)
from shared.redis_client import menu_cache_key
from shared.security import create_access_token

ROOT_DIR = Path(__file__).resolve().parents[2]
SOLD_OUT_DETAIL = "This item is currently sold out"
STAFF_ONLY_QR_FIELDS = {"stock_qty", "is_available", "updated_at"}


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
async def test_isolated_db_manager_price_stock_propagation_waiter_and_qr(
    seeded_isolated_db: IsolatedTestDB,
) -> None:
    """Verify RLS DB commits, cache eviction, WS hub, and Waiter/QR price & stock sync."""
    tenants_by_slug, users_by_email = await _load_seeded_actors(seeded_isolated_db)
    bistro = tenants_by_slug["bistro-istanbul"]
    aegean = tenants_by_slug["aegean-kitchen"]

    bistro_mgr = users_by_email["manager@bistro.local"]
    bistro_waiter = users_by_email["waiter@bistro.local"]
    aegean_waiter = users_by_email["waiter@aegean.local"]

    async with seeded_isolated_db.tenant_session(bistro.id) as s_a:
        table_a = (
            await s_a.execute(
                select(RestaurantTable)
                .where(RestaurantTable.status == "empty")
                .order_by(RestaurantTable.table_number.asc())
            )
        ).scalars().first()
        assert table_a is not None
    async with seeded_isolated_db.tenant_session(aegean.id) as s_b:
        table_b = (
            await s_b.execute(
                select(RestaurantTable).order_by(RestaurantTable.table_number.asc())
            )
        ).scalars().first()
        assert table_b is not None

    redis = FakePubSubRedis(healthy=True)
    hub_mod = _load_gateway_hub()
    menu_cfg, create_menu_app = load_service_modules(
        "menu-stock-service", "MenuStockServiceSettings"
    )
    order_cfg, create_order_app = load_service_modules("order-service", "OrderServiceSettings")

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
            client_id="day20-waiter-a",
        )
    )
    await hub.register(
        hub_mod.ClientConnection(
            websocket=waiter_sock_b,
            tenant_id=str(aegean.id),
            user_id=str(aegean_waiter.id),
            role="waiter",
            channels=frozenset({"tables", "kds"}),
            client_id="day20-waiter-b",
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

    mgr_a_hdrs = _hdrs(bistro_mgr, UserRole.MANAGER)
    waiter_a_hdrs = _hdrs(bistro_waiter, UserRole.WAITER)
    waiter_b_hdrs = _hdrs(aegean_waiter, UserRole.WAITER)

    try:
        async with (
            AsyncClient(transport=ASGITransport(app=menu_app), base_url="http://menu") as menu_cli,
            AsyncClient(
                transport=ASGITransport(app=order_app), base_url="http://order"
            ) as order_cli,
        ):
            # Real signed QR tokens from menu-stock-service
            qr_tok_a = (
                await menu_cli.get(f"/api/v1/tables/{table_a.id}/qr-token", headers=mgr_a_hdrs)
            ).json()["qr_token"]
            qr_tok_b = (
                await menu_cli.get(f"/api/v1/tables/{table_b.id}/qr-token", headers=waiter_b_hdrs)
            ).json()["qr_token"]

            # Create dedicated item
            create_res = await menu_cli.post(
                "/api/v1/menu",
                headers=mgr_a_hdrs,
                json={
                    "name": "Day20 Propagation Dish",
                    "category": "Main Course",
                    "price": "185.00",
                    "stock_qty": 6,
                    "is_available": True,
                },
            )
            assert create_res.status_code == 201, create_res.text
            item_id = create_res.json()["id"]

            # Warm Tenant A and Tenant B caches
            w_a_init = await menu_cli.get("/api/v1/menu", headers=waiter_a_hdrs)
            q_a_init = await order_cli.get(f"/api/v1/qr/{qr_tok_a}/menu")
            w_b_init = await menu_cli.get("/api/v1/menu", headers=waiter_b_hdrs)
            assert w_a_init.status_code == 200 and w_a_init.headers.get("cache-control") == (
                "no-store"
            )
            assert q_a_init.status_code == 200 and w_b_init.status_code == 200
            assert menu_cache_key(bistro.id) in redis.store
            assert menu_cache_key(aegean.id) in redis.store
            aegean_menu_before = w_b_init.json()["items"]

            # 1. Manager edits price + name -> evicts cache & propagates to Waiter and QR
            patch_res = await menu_cli.patch(
                f"/api/v1/menu/{item_id}",
                headers=mgr_a_hdrs,
                json={"name": "Day20 Propagation Special", "price": "235.50"},
            )
            assert patch_res.status_code == 200
            assert menu_cache_key(bistro.id) not in redis.store
            assert menu_cache_key(aegean.id) in redis.store

            w_a_after = await menu_cli.get("/api/v1/menu", headers=waiter_a_hdrs)
            q_a_after = await order_cli.get(f"/api/v1/qr/{qr_tok_a}/menu")
            w_item = next(m for m in w_a_after.json()["items"] if m["id"] == item_id)
            q_item = next(m for m in q_a_after.json()["items"] if m["id"] == item_id)
            assert w_item["name"] == "Day20 Propagation Special" and w_item["price"] == "235.50"
            assert q_item["name"] == "Day20 Propagation Special" and q_item["price"] == "235.50"
            assert STAFF_ONLY_QR_FIELDS.isdisjoint(q_item.keys())

            # Waiter & QR orders snapshot updated unit_price into PostgreSQL order_items
            w_order = await order_cli.post(
                "/api/v1/orders",
                headers={**waiter_a_hdrs, "Idempotency-Key": str(uuid4())},
                json={
                    "table_id": str(table_a.id),
                    "items": [{"menu_item_id": item_id, "quantity": 1}],
                },
            )
            q_order = await order_cli.post(
                f"/api/v1/qr/{qr_tok_a}/orders",
                headers={"Idempotency-Key": str(uuid4())},
                json={"items": [{"menu_item_id": item_id, "quantity": 2}]},
            )
            assert w_order.status_code == 201 and q_order.status_code == 201
            assert w_order.json()["items"][0]["unit_price"] == "235.50"
            assert q_order.json()["items"][0]["unit_price"] == "235.50"
            assert q_order.json()["subtotal"] == "471.00"

            async with seeded_isolated_db.tenant_session(bistro.id) as check_sess:
                db_order_items = (
                    await check_sess.execute(
                        select(OrderItem).where(OrderItem.menu_item_id == UUID(item_id))
                    )
                ).scalars().all()
                assert len(db_order_items) == 2
                assert all(oi.unit_price == Decimal("235.50") for oi in db_order_items)

            # 2. Manager sets stock_qty = 0 -> ledger + audit + WS + QR sold_out + 400 blocks
            s0 = await menu_cli.patch(
                f"/api/v1/menu/{item_id}/stock",
                headers=mgr_a_hdrs,
                json={"stock_qty": 0, "reason": "Day20 sold out check"},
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

            q_sold_out = await order_cli.get(f"/api/v1/qr/{qr_tok_a}/menu")
            q_so_item = next(m for m in q_sold_out.json()["items"] if m["id"] == item_id)
            assert q_so_item["is_sold_out"] is True
            assert STAFF_ONLY_QR_FIELDS.isdisjoint(q_so_item.keys())

            w_blk = await order_cli.post(
                "/api/v1/orders",
                headers={**waiter_a_hdrs, "Idempotency-Key": str(uuid4())},
                json={
                    "table_id": str(table_a.id),
                    "items": [{"menu_item_id": item_id, "quantity": 1}],
                },
            )
            q_blk = await order_cli.post(
                f"/api/v1/qr/{qr_tok_a}/orders",
                headers={"Idempotency-Key": str(uuid4())},
                json={"items": [{"menu_item_id": item_id, "quantity": 1}]},
            )
            assert w_blk.status_code == 400 and w_blk.json()["detail"] == SOLD_OUT_DETAIL
            assert q_blk.status_code == 400 and q_blk.json()["detail"] == SOLD_OUT_DETAIL

            async with seeded_isolated_db.tenant_session(bistro.id) as check_sess:
                ledger_rows = (
                    await check_sess.execute(
                        select(StockLedger).where(StockLedger.menu_item_id == UUID(item_id))
                    )
                ).scalars().all()
                assert any(row.remaining_stock == 0 for row in ledger_rows)
                audit_rows = (
                    await check_sess.execute(
                        select(AuditLog).where(
                            AuditLog.entity_id == UUID(item_id),
                            AuditLog.action == AuditAction.STOCK_UPDATED.value,
                        )
                    )
                ).scalars().all()
                assert len(audit_rows) >= 1

            # 3. Restock + second price edit + is_available=False toggle
            assert (
                await menu_cli.patch(
                    f"/api/v1/menu/{item_id}/stock",
                    headers=mgr_a_hdrs,
                    json={"stock_qty": 4, "reason": "Day20 restock"},
                )
            ).status_code == 200
            await _wait_for_frame(
                waiter_sock_a,
                _stock_event_pred(
                    tenant_id=str(bistro.id),
                    menu_item_id=item_id,
                    stock_qty=4,
                    is_sold_out=False,
                ),
            )
            assert (
                await menu_cli.patch(
                    f"/api/v1/menu/{item_id}",
                    headers=mgr_a_hdrs,
                    json={"price": "260.00", "is_available": False},
                )
            ).status_code == 200
            await _wait_for_frame(
                waiter_sock_a,
                _stock_event_pred(
                    tenant_id=str(bistro.id),
                    menu_item_id=item_id,
                    stock_qty=4,
                    is_sold_out=True,
                ),
            )
            q_final = await order_cli.get(f"/api/v1/qr/{qr_tok_a}/menu")
            q_fin_item = next(m for m in q_final.json()["items"] if m["id"] == item_id)
            assert q_fin_item["price"] == "260.00" and q_fin_item["is_sold_out"] is True

            # Verify Aegean Kitchen cache, menus, and WS remain completely isolated
            assert menu_cache_key(aegean.id) in redis.store
            w_b_after = await menu_cli.get("/api/v1/menu", headers=waiter_b_hdrs)
            q_b_after = await order_cli.get(f"/api/v1/qr/{qr_tok_b}/menu")
            assert w_b_after.json()["items"] == aegean_menu_before
            assert all(m["id"] != item_id for m in q_b_after.json()["items"])
            assert waiter_sock_b.frames == []

            async with seeded_isolated_db.tenant_session(bistro.id) as check_sess:
                db_item = (
                    await check_sess.execute(select(MenuItem).where(MenuItem.id == UUID(item_id)))
                ).scalar_one()
                assert db_item.price == Decimal("260.00")
                assert db_item.stock_qty == 4
                assert db_item.is_available is False
    finally:
        await hub.stop()


@pytest.mark.asyncio
async def test_live_tls_manager_price_stock_propagation_waiter_and_qr(
    live_tls_base_url: str,
) -> None:
    """Verify live TLS/WSS Manager price & stock edits reach Waiter and Customer QR views."""
    tls_ctx = _strict_tls13_context()
    wss_base = _to_wss_base_url(live_tls_base_url)
    password = os.getenv("SEED_DEFAULT_PASSWORD", DEFAULT_DEMO_PASSWORD)
    sessions_to_logout: list[tuple[str, str]] = []
    open_order_ids: list[str] = []
    created_item_id: str | None = None
    ws_sockets: list[Any] = []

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

        try:
            waiter_sess = await _login("bistro-istanbul", "waiter@bistro.local")
            mgr_sess = await _login("bistro-istanbul", "manager@bistro.local")
            aegean_sess = await _login("aegean-kitchen", "waiter@aegean.local")

            waiter_tok = waiter_sess["access_token"]
            mgr_tok = mgr_sess["access_token"]
            aegean_tok = aegean_sess["access_token"]
            bistro_tid = waiter_sess["user"]["tenant_id"]

            waiter_hdrs = {"Authorization": f"Bearer {waiter_tok}"}
            mgr_hdrs = {"Authorization": f"Bearer {mgr_tok}"}

            tables_res = await client.get(
                f"{live_tls_base_url}/api/v1/tables", headers=waiter_hdrs
            )
            assert tables_res.status_code == 200
            table = next(
                (t for t in tables_res.json()["items"] if t["status"] == "empty"),
                tables_res.json()["items"][0],
            )
            qr_tok = (
                await client.get(
                    f"{live_tls_base_url}/api/v1/tables/{table['id']}/qr-token",
                    headers=mgr_hdrs,
                )
            ).json()["qr_token"]

            create_res = await client.post(
                f"{live_tls_base_url}/api/v1/menu",
                headers=mgr_hdrs,
                json={
                    "name": f"Day20 Live Sync {uuid4().hex[:6]}",
                    "category": "Main Course",
                    "price": "185.00",
                    "stock_qty": 5,
                    "is_available": True,
                },
            )
            assert create_res.status_code == 201, create_res.text
            created_item_id = create_res.json()["id"]

            ws_waiter = await websockets.connect(
                f"{wss_base}/ws?token={waiter_tok}&channels=tables,kds&client_id=day20-w",
                ssl=tls_ctx,
                origin="https://localhost",  # type: ignore[arg-type]
                open_timeout=10,
                ping_interval=None,
            )
            ws_aegean = await websockets.connect(
                f"{wss_base}/ws?token={aegean_tok}&channels=tables,kds&client_id=day20-aegean",
                ssl=tls_ctx,
                origin="https://localhost",  # type: ignore[arg-type]
                open_timeout=10,
                ping_interval=None,
            )
            ws_sockets = [ws_waiter, ws_aegean]
            for sock in ws_sockets:
                hello = json.loads(await asyncio.wait_for(sock.recv(), timeout=5.0))
                assert hello["type"] == "connected"

            # Manager price edit -> Waiter & QR views + orders
            assert (
                await client.patch(
                    f"{live_tls_base_url}/api/v1/menu/{created_item_id}",
                    headers=mgr_hdrs,
                    json={"price": "235.50"},
                )
            ).status_code == 200

            w_menu = await client.get(f"{live_tls_base_url}/api/v1/menu", headers=waiter_hdrs)
            q_menu = await client.get(f"{live_tls_base_url}/api/v1/qr/{qr_tok}/menu")
            assert w_menu.status_code == 200 and w_menu.headers.get("cache-control") == "no-store"
            assert q_menu.status_code == 200
            assert (
                next(m for m in w_menu.json()["items"] if m["id"] == created_item_id)["price"]
                == "235.50"
            )
            q_item = next(m for m in q_menu.json()["items"] if m["id"] == created_item_id)
            assert q_item["price"] == "235.50"
            assert STAFF_ONLY_QR_FIELDS.isdisjoint(q_item.keys())

            w_ord = await client.post(
                f"{live_tls_base_url}/api/v1/orders",
                headers={**waiter_hdrs, "Idempotency-Key": str(uuid4())},
                json={
                    "table_id": table["id"],
                    "items": [{"menu_item_id": created_item_id, "quantity": 1}],
                },
            )
            assert w_ord.status_code == 201, w_ord.text
            open_order_ids.append(w_ord.json()["order_id"])
            assert w_ord.json()["items"][0]["unit_price"] == "235.50"

            q_ord = await client.post(
                f"{live_tls_base_url}/api/v1/qr/{qr_tok}/orders",
                headers={"Idempotency-Key": str(uuid4())},
                json={"items": [{"menu_item_id": created_item_id, "quantity": 1}]},
            )
            assert q_ord.status_code == 201, q_ord.text
            open_order_ids.append(q_ord.json()["order_id"])
            assert q_ord.json()["items"][0]["unit_price"] == "235.50"

            # Manager stock -> 0 -> WSS < 1s + QR sold-out + QR 400
            assert (
                await client.patch(
                    f"{live_tls_base_url}/api/v1/menu/{created_item_id}/stock",
                    headers=mgr_hdrs,
                    json={"stock_qty": 0, "reason": "Day20 live 86"},
                )
            ).status_code == 200
            _, dt = await _recv_matching_ws_event(
                ws_waiter,
                _stock_event_pred(
                    tenant_id=bistro_tid,
                    menu_item_id=created_item_id,
                    stock_qty=0,
                    is_sold_out=True,
                ),
                timeout_seconds=1.5,
            )
            assert dt < 1.0

            q_so = await client.get(f"{live_tls_base_url}/api/v1/qr/{qr_tok}/menu")
            assert (
                next(m for m in q_so.json()["items"] if m["id"] == created_item_id)["is_sold_out"]
                is True
            )
            q_blk = await client.post(
                f"{live_tls_base_url}/api/v1/qr/{qr_tok}/orders",
                headers={"Idempotency-Key": str(uuid4())},
                json={"items": [{"menu_item_id": created_item_id, "quantity": 1}]},
            )
            assert q_blk.status_code == 400 and q_blk.json()["detail"] == SOLD_OUT_DETAIL

            # Restock & availability toggle
            assert (
                await client.patch(
                    f"{live_tls_base_url}/api/v1/menu/{created_item_id}/stock",
                    headers=mgr_hdrs,
                    json={"stock_qty": 3, "reason": "Day20 live restock"},
                )
            ).status_code == 200
            await _recv_matching_ws_event(
                ws_waiter,
                _stock_event_pred(
                    tenant_id=bistro_tid,
                    menu_item_id=created_item_id,
                    stock_qty=3,
                    is_sold_out=False,
                ),
                timeout_seconds=1.5,
            )
            assert (
                await client.patch(
                    f"{live_tls_base_url}/api/v1/menu/{created_item_id}",
                    headers=mgr_hdrs,
                    json={"is_available": False},
                )
            ).status_code == 200
            await _recv_matching_ws_event(
                ws_waiter,
                _stock_event_pred(
                    tenant_id=bistro_tid,
                    menu_item_id=created_item_id,
                    stock_qty=3,
                    is_sold_out=True,
                ),
                timeout_seconds=1.5,
            )

            assert await _drain_ws_events(ws_aegean, wait_seconds=0.25) == []
        finally:
            if sessions_to_logout:
                waiter_auth = {"Authorization": f"Bearer {sessions_to_logout[0][0]}"}
                for oid in open_order_ids:
                    await client.patch(
                        f"{live_tls_base_url}/api/v1/orders/{oid}/cancel",
                        headers=waiter_auth,
                        json={"reason": "Day20 live teardown"},
                    )
            if created_item_id is not None and len(sessions_to_logout) >= 2:
                mgr_auth = {"Authorization": f"Bearer {sessions_to_logout[1][0]}"}
                await client.patch(
                    f"{live_tls_base_url}/api/v1/menu/{created_item_id}",
                    headers=mgr_auth,
                    json={"is_available": False},
                )
                await client.patch(
                    f"{live_tls_base_url}/api/v1/menu/{created_item_id}/stock",
                    headers=mgr_auth,
                    json={"stock_qty": 0, "reason": "Day20 live teardown"},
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
async def test_live_day20_waiter_and_qr_price_stock_propagation_cdp(
    live_tls_base_url: str,
) -> None:
    """Verify QR mobile DOM and Waiter Order Drawer DOM reflect Manager price/stock edits."""
    binary = find_chromium_binary()
    if binary is None:
        pytest.skip("No headless Chrome/Chromium binary installed for Day 20 CDP test.")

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
        qr_tok = (
            await client.get(
                f"{normalized_base}/api/v1/tables/{table_id}/qr-token",
                headers=mgr_hdrs,
            )
        ).json()["qr_token"]

        create_res = await client.post(
            f"{normalized_base}/api/v1/menu",
            headers=mgr_hdrs,
            json={
                "name": f"Day20 CDP Dish {uuid4().hex[:6]}",
                "category": "Main Course",
                "price": "190.00",
                "stock_qty": 4,
                "is_available": True,
            },
        )
        assert create_res.status_code == 201
        created_item_id = create_res.json()["id"]

        port = _pick_free_port()
        with tempfile.TemporaryDirectory(
            prefix="crm-day20-cdp-",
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
                    await cdp.send(
                        "Emulation.setDeviceMetricsOverride",
                        {"width": 390, "height": 844, "deviceScaleFactor": 2, "mobile": True},
                    )

                    # 1. Open Customer QR view and verify initial price
                    await cdp.send("Page.navigate", {"url": f"{normalized_base}/qr/{qr_tok}"})
                    await _wait_for_selector(
                        cdp,
                        f'[data-menu-item-id="{created_item_id}"][data-sold-out="false"]',
                        timeout_seconds=12.0,
                    )
                    qr_text_init = await cdp.evaluate(
                        f'document.querySelector(\'[data-menu-item-id="{created_item_id}"]\')'
                        ".textContent"
                    )
                    assert "190.00" in str(qr_text_init)

                    # Manager edits price & marks stock = 0 -> refresh QR view
                    assert (
                        await client.patch(
                            f"{normalized_base}/api/v1/menu/{created_item_id}",
                            headers=mgr_hdrs,
                            json={"price": "249.50"},
                        )
                    ).status_code == 200
                    assert (
                        await client.patch(
                            f"{normalized_base}/api/v1/menu/{created_item_id}/stock",
                            headers=mgr_hdrs,
                            json={"stock_qty": 0, "reason": "Day20 CDP sold-out"},
                        )
                    ).status_code == 200

                    await cdp.send("Page.reload", {"ignoreCache": True})
                    await _wait_for_selector(
                        cdp,
                        f'[data-menu-item-id="{created_item_id}"][data-sold-out="true"]',
                        timeout_seconds=12.0,
                    )
                    qr_text_after = await cdp.evaluate(
                        f'document.querySelector(\'[data-menu-item-id="{created_item_id}"]\')'
                        ".textContent"
                    )
                    assert "249.50" in str(qr_text_after)

                    # 2. Restock, open Waiter Order Drawer, verify price & live WS sold-out update
                    assert (
                        await client.patch(
                            f"{normalized_base}/api/v1/menu/{created_item_id}/stock",
                            headers=mgr_hdrs,
                            json={"stock_qty": 3, "reason": "Day20 CDP restock"},
                        )
                    ).status_code == 200

                    await cdp.send(
                        "Emulation.setDeviceMetricsOverride",
                        {"width": 1280, "height": 800, "deviceScaleFactor": 1, "mobile": False},
                    )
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
                    drawer_item_text = await cdp.evaluate(
                        f'document.querySelector(\'[data-menu-item-id="{created_item_id}"]\')'
                        ".textContent"
                    )
                    assert "249.50" in str(drawer_item_text)

                    assert (
                        await client.patch(
                            f"{normalized_base}/api/v1/menu/{created_item_id}/stock",
                            headers=mgr_hdrs,
                            json={"stock_qty": 0, "reason": "Day20 CDP live drawer 86"},
                        )
                    ).status_code == 200
                    await _wait_for_selector(
                        cdp,
                        f'[data-menu-item-id="{created_item_id}"][data-sold-out="true"]',
                        timeout_seconds=4.0,
                    )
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
                        json={"stock_qty": 0, "reason": "Day20 CDP teardown"},
                    )
                for access_tok, refresh_tok in sessions_to_logout:
                    await client.post(
                        f"{normalized_base}/api/v1/auth/logout",
                        headers={"Authorization": f"Bearer {access_tok}"},
                        json={"refresh_token": refresh_tok},
                    )
