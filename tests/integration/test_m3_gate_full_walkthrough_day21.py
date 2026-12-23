"""Day 21 Milestone 3 Gate integration walkthrough covering US-1..5 & API edge-case fixes.

Layer 1 (`seeded_isolated_db`):
    Mounts `auth-service`, `menu-stock-service`, `order-service`, `billing-reports-service`,
    `StockWorker`, and `TenantRoomHub` (`realtime-gateway`) against an isolated PostgreSQL 16
    database under `restaurant_app` (`NOSUPERUSER NOBYPASSRLS`). Walks through all 5 User Stories:
    - Auth login + `Cache-Control: no-store` on `/auth/me`, `/menu`, `/tables`, QR token, audit logs
    - Manager creates dish, edits price, explicit-null `PATCH /api/v1/menu/{id}` returns `422`
    - US-1 Waiter order + US-3 Customer QR order -> `StockWorker` writes `stock_ledger`
      -> Chef receives `new_order` WS events
    - US-2 Chef marks `preparing` -> `ready` -> Waiter receives `order_ready` WS events -> delivered
    - US-4 Cashier previews merged check & closes bill -> Waiter receives `table_status_changed`
      (`empty`) -> `BILL_CLOSED` persisted in `audit_logs`
    - US-5 Manager verifies revenue report, audit logs, QR token rotation (old `401`, new `200`),
      and zero cross-tenant leakage to `aegean-kitchen`.

Layer 2 (`live_tls_base_url`):
    Exercises all 5 User Stories live against Nginx TLS 1.3 (`https://localhost`) and WSS
    (`wss://localhost`) using a temporary menu item cleaned up in `finally`, plus Day 21 checks
    (`422` explicit null on `PATCH /api/v1/menu/{id}`, `Cache-Control: no-store` on `/auth/me` and
    `/tables/{id}/qr-token`, and zero cross-tenant WS frames to Aegean Kitchen).
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import ssl
import sys
import time
from datetime import UTC, datetime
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
from sqlalchemy import select
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, IsolatedTestDB
from tests.integration.test_concurrent_stock_and_rls import load_service_modules
from tests.unit.test_realtime_gateway_day09 import FakePubSubRedis
from tests.unit.test_stock_worker_day10 import _load_worker_module

from shared.audit import AuditAction
from shared.models import MenuItem, RestaurantTable, StockLedger, Tenant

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
    timeout_seconds: float = 1.5,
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
    timeout_seconds: float = 2.0,
) -> dict[str, Any]:
    deadline = time.perf_counter() + timeout_seconds
    while True:
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            raise AssertionError(f"Timed out after {timeout_seconds:.2f}s waiting for WS event")
        raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
        msg = json.loads(raw)
        if msg.get("type") == "pong":
            continue
        if predicate(msg):
            return msg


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


@pytest.mark.asyncio
async def test_isolated_db_m3_gate_all_five_user_stories_walkthrough(
    seeded_isolated_db: IsolatedTestDB,
) -> None:
    """Walk through US-1..5 end-to-end against isolated PostgreSQL 16 under RLS."""
    password = DEFAULT_DEMO_PASSWORD
    async with seeded_isolated_db.admin_session_factory() as s_admin:
        tenants = {
            t.slug: t for t in (await s_admin.execute(select(Tenant))).scalars().all()
        }
    bistro = tenants["bistro-istanbul"]
    aegean = tenants["aegean-kitchen"]

    async with seeded_isolated_db.tenant_session(bistro.id) as s_a:
        table = (
            await s_a.execute(
                select(RestaurantTable)
                .where(RestaurantTable.status == "empty")
                .order_by(RestaurantTable.table_number.asc())
            )
        ).scalars().first()
        assert table is not None

    redis = FakePubSubRedis(healthy=True)
    hub_mod = _load_gateway_hub()
    worker_mod = _load_worker_module()

    auth_cfg, create_auth_app = load_service_modules("auth-service", "AuthServiceSettings")
    menu_cfg, create_menu_app = load_service_modules(
        "menu-stock-service", "MenuStockServiceSettings"
    )
    order_cfg, create_order_app = load_service_modules("order-service", "OrderServiceSettings")
    bill_cfg, create_bill_app = load_service_modules(
        "billing-reports-service", "BillingReportsServiceSettings"
    )

    auth_app = create_auth_app(
        auth_cfg(jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET),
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
    bill_app = create_bill_app(
        bill_cfg(jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET),
        redis_client=redis,
        db_engine=seeded_isolated_db.app_engine,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )
    worker = worker_mod.StockWorker(seeded_isolated_db.app_session_factory, redis)
    hub = hub_mod.TenantRoomHub(redis, poll_timeout=0.01)
    await hub.start()

    try:
        async with (
            AsyncClient(transport=ASGITransport(app=auth_app), base_url="http://auth") as auth_cli,
            AsyncClient(transport=ASGITransport(app=menu_app), base_url="http://menu") as menu_cli,
            AsyncClient(
                transport=ASGITransport(app=order_app), base_url="http://order"
            ) as order_cli,
            AsyncClient(transport=ASGITransport(app=bill_app), base_url="http://bill") as bill_cli,
        ):
            async def _login(slug: str, email: str) -> dict[str, Any]:
                resp = await auth_cli.post(
                    "/api/v1/auth/login",
                    json={"tenant_slug": slug, "email": email, "password": password},
                )
                assert resp.status_code == 200, resp.text
                return dict(resp.json())

            waiter_sess = await _login("bistro-istanbul", "waiter@bistro.local")
            chef_sess = await _login("bistro-istanbul", "chef@bistro.local")
            cashier_sess = await _login("bistro-istanbul", "cashier@bistro.local")
            mgr_sess = await _login("bistro-istanbul", "manager@bistro.local")
            aegean_sess = await _login("aegean-kitchen", "waiter@aegean.local")

            waiter_hdrs = {"Authorization": f"Bearer {waiter_sess['access_token']}"}
            chef_hdrs = {"Authorization": f"Bearer {chef_sess['access_token']}"}
            cashier_hdrs = {"Authorization": f"Bearer {cashier_sess['access_token']}"}
            mgr_hdrs = {"Authorization": f"Bearer {mgr_sess['access_token']}"}

            chef_sock = _RecordingWebSocket()
            waiter_sock = _RecordingWebSocket()
            aegean_sock = _RecordingWebSocket()
            await hub.register(
                hub_mod.ClientConnection(
                    websocket=chef_sock,
                    tenant_id=str(bistro.id),
                    user_id=chef_sess["user"]["id"],
                    role="chef",
                    channels=frozenset({"kds"}),
                    client_id="m3-chef",
                )
            )
            await hub.register(
                hub_mod.ClientConnection(
                    websocket=waiter_sock,
                    tenant_id=str(bistro.id),
                    user_id=waiter_sess["user"]["id"],
                    role="waiter",
                    channels=frozenset({"tables", "kds"}),
                    client_id="m3-waiter",
                )
            )
            await hub.register(
                hub_mod.ClientConnection(
                    websocket=aegean_sock,
                    tenant_id=str(aegean.id),
                    user_id=aegean_sess["user"]["id"],
                    role="waiter",
                    channels=frozenset({"tables", "kds"}),
                    client_id="m3-aegean",
                )
            )

            # Day 21 Cache-Control: no-store checks on credential/state endpoints
            me_res = await auth_cli.get("/api/v1/auth/me", headers=mgr_hdrs)
            assert me_res.status_code == 200 and me_res.headers.get("cache-control") == "no-store"
            menu_res = await menu_cli.get("/api/v1/menu", headers=waiter_hdrs)
            assert menu_res.status_code == 200 and menu_res.headers.get("cache-control") == (
                "no-store"
            )
            tables_res = await menu_cli.get("/api/v1/tables", headers=waiter_hdrs)
            assert tables_res.status_code == 200 and tables_res.headers.get("cache-control") == (
                "no-store"
            )
            qr_issue = await menu_cli.get(
                f"/api/v1/tables/{table.id}/qr-token", headers=mgr_hdrs
            )
            assert qr_issue.status_code == 200 and qr_issue.headers.get("cache-control") == (
                "no-store"
            )
            qr_tok = qr_issue.json()["qr_token"]

            # Manager creates dish, updates price, and explicit-null PATCH returns 422
            created = await menu_cli.post(
                "/api/v1/menu",
                headers=mgr_hdrs,
                json={
                    "name": "M3 Gate Dish",
                    "category": "Main Course",
                    "price": "150.00",
                    "stock_qty": 10,
                    "is_available": True,
                },
            )
            assert created.status_code == 201
            item_id = created.json()["id"]

            bad_null = await menu_cli.patch(
                f"/api/v1/menu/{item_id}", headers=mgr_hdrs, json={"price": None}
            )
            assert bad_null.status_code == 422

            edited = await menu_cli.patch(
                f"/api/v1/menu/{item_id}", headers=mgr_hdrs, json={"price": "200.00"}
            )
            assert edited.status_code == 200

            w_menu = await menu_cli.get("/api/v1/menu", headers=waiter_hdrs)
            q_menu = await order_cli.get(f"/api/v1/qr/{qr_tok}/menu")
            assert next(m for m in w_menu.json()["items"] if m["id"] == item_id)["price"] == (
                "200.00"
            )
            assert next(m for m in q_menu.json()["items"] if m["id"] == item_id)["price"] == (
                "200.00"
            )

            # US-1 Waiter Order + US-3 Customer QR Order
            w_order = await order_cli.post(
                "/api/v1/orders",
                headers={**waiter_hdrs, "Idempotency-Key": str(uuid4())},
                json={
                    "table_id": str(table.id),
                    "items": [{"menu_item_id": item_id, "quantity": 1}],
                },
            )
            q_order = await order_cli.post(
                f"/api/v1/qr/{qr_tok}/orders",
                headers={"Idempotency-Key": str(uuid4())},
                json={"items": [{"menu_item_id": item_id, "quantity": 2}]},
            )
            assert w_order.status_code == 201 and q_order.status_code == 201
            w_order_id = w_order.json()["order_id"]
            q_order_id = q_order.json()["order_id"]

            # StockWorker drains both jobs into stock_ledger
            assert await worker.pop_and_process_once() is True
            assert await worker.pop_and_process_once() is True
            async with seeded_isolated_db.tenant_session(bistro.id) as check_sess:
                ledger_rows = (
                    await check_sess.execute(
                        select(StockLedger).where(StockLedger.menu_item_id == UUID(item_id))
                    )
                ).scalars().all()
                assert len(ledger_rows) >= 2
                db_item = (
                    await check_sess.execute(select(MenuItem).where(MenuItem.id == UUID(item_id)))
                ).scalar_one()
                assert db_item.stock_qty == 7

            # US-2 Chef receives new_order WS and transitions both to Ready -> Waiter Delivered
            for oid in (w_order_id, q_order_id):
                await _wait_for_frame(
                    chef_sock,
                    lambda f, target=oid: f.get("event") == "new_order"
                    and f.get("order_id") == target,
                )
                assert (
                    await order_cli.patch(f"/api/v1/orders/{oid}/preparing", headers=chef_hdrs)
                ).status_code == 200
                assert (
                    await order_cli.patch(f"/api/v1/orders/{oid}/ready", headers=chef_hdrs)
                ).status_code == 200
                await _wait_for_frame(
                    waiter_sock,
                    lambda f, target=oid: f.get("event") == "order_ready"
                    and f.get("order_id") == target,
                )
                assert (
                    await order_cli.patch(f"/api/v1/orders/{oid}/delivered", headers=waiter_hdrs)
                ).status_code == 200

            # US-4 Cashier previews merged bill and closes it
            preview = await bill_cli.get(f"/api/v1/bills/table/{table.id}", headers=cashier_hdrs)
            assert preview.status_code == 200
            assert preview.json()["can_close"] is True
            assert Decimal(preview.json()["subtotal"]) == Decimal("600.00")

            close_res = await bill_cli.post(
                "/api/v1/bills/close",
                headers=cashier_hdrs,
                json={"table_id": str(table.id), "payment_method": "card"},
            )
            assert close_res.status_code == 201
            grand_total = Decimal(close_res.json()["grand_total"])

            await _wait_for_frame(
                waiter_sock,
                lambda f: f.get("event") == "table_status_changed"
                and f.get("table_id") == str(table.id)
                and f.get("status") == "empty",
            )

            # US-5 Manager verifies revenue report, audit logs, and QR rotation
            today_str = datetime.now(UTC).date().isoformat()
            rev_res = await bill_cli.get(
                f"/api/v1/reports/revenue?from={today_str}&to={today_str}", headers=mgr_hdrs
            )
            assert rev_res.status_code == 200
            assert Decimal(rev_res.json()["summary"]["total_revenue"]) >= grand_total

            rot_res = await menu_cli.post(
                f"/api/v1/tables/{table.id}/qr-token/rotate", headers=mgr_hdrs
            )
            assert rot_res.status_code == 200 and rot_res.headers.get("cache-control") == "no-store"
            new_qr_tok = rot_res.json()["qr_token"]
            assert (await order_cli.get(f"/api/v1/qr/{qr_tok}/menu")).status_code == 401
            assert (await order_cli.get(f"/api/v1/qr/{new_qr_tok}/menu")).status_code == 200

            audit_res = await menu_cli.get("/api/v1/audit-logs?limit=50", headers=mgr_hdrs)
            assert audit_res.status_code == 200
            assert audit_res.headers.get("cache-control") == "no-store"
            actions = {entry["action"] for entry in audit_res.json()["items"]}
            assert AuditAction.BILL_CLOSED.value in actions
            assert AuditAction.QR_TOKEN_ROTATED.value in actions

            # Zero cross-tenant leakage to Aegean Kitchen
            assert aegean_sock.frames == []
    finally:
        await hub.stop()


@pytest.mark.asyncio
async def test_live_tls_m3_gate_full_stack_dry_run(live_tls_base_url: str) -> None:
    """Live TLS/WSS dry run across US-1..5 plus Day 21 API edge-case checks."""
    tls_ctx = _strict_tls13_context()
    wss_base = _to_wss_base_url(live_tls_base_url)
    password = os.getenv("SEED_DEFAULT_PASSWORD", DEFAULT_DEMO_PASSWORD)
    sessions_to_logout: list[tuple[str, str]] = []
    open_order_ids: list[str] = []
    created_item_id: str | None = None
    ws_sockets: list[Any] = []

    async with httpx.AsyncClient(verify=tls_ctx, timeout=15.0) as client:
        try:
            probes = await asyncio.gather(
                client.get(f"{live_tls_base_url}/api/v1/auth/readyz"),
                client.get(f"{live_tls_base_url}/api/v1/menu/readyz"),
                client.get(f"{live_tls_base_url}/api/v1/orders/readyz"),
                client.get(f"{live_tls_base_url}/api/v1/bills/readyz"),
                client.get(f"{live_tls_base_url}/ws/readyz"),
            )
        except httpx.HTTPError as exc:
            pytest.skip(f"Live TLS stack unreachable at {live_tls_base_url}: {exc}")
        if any(r.status_code != 200 for r in probes):
            pytest.skip("Not all live services are ready.")

        async def _login(slug: str, email: str) -> dict[str, Any]:
            resp = await client.post(
                f"{live_tls_base_url}/api/v1/auth/login",
                json={"tenant_slug": slug, "email": email, "password": password},
            )
            assert resp.status_code == 200, resp.text
            body = dict(resp.json())
            sessions_to_logout.append((body["access_token"], body["refresh_token"]))
            return body

        try:
            waiter_sess = await _login("bistro-istanbul", "waiter@bistro.local")
            chef_sess = await _login("bistro-istanbul", "chef@bistro.local")
            cashier_sess = await _login("bistro-istanbul", "cashier@bistro.local")
            mgr_sess = await _login("bistro-istanbul", "manager@bistro.local")
            aegean_sess = await _login("aegean-kitchen", "waiter@aegean.local")

            waiter_hdrs = {"Authorization": f"Bearer {waiter_sess['access_token']}"}
            chef_hdrs = {"Authorization": f"Bearer {chef_sess['access_token']}"}
            cashier_hdrs = {"Authorization": f"Bearer {cashier_sess['access_token']}"}
            mgr_hdrs = {"Authorization": f"Bearer {mgr_sess['access_token']}"}

            # Day 21 no-store header checks
            me_res = await client.get(f"{live_tls_base_url}/api/v1/auth/me", headers=mgr_hdrs)
            assert me_res.status_code == 200 and me_res.headers.get("cache-control") == "no-store"

            tables_res = await client.get(
                f"{live_tls_base_url}/api/v1/tables", headers=waiter_hdrs
            )
            assert tables_res.status_code == 200
            table = next(
                (t for t in tables_res.json()["items"] if t["status"] == "empty"),
                None,
            )
            if table is None:
                pytest.skip("No empty table available in live Bistro seed.")

            qr_res = await client.get(
                f"{live_tls_base_url}/api/v1/tables/{table['id']}/qr-token",
                headers=mgr_hdrs,
            )
            assert qr_res.status_code == 200 and qr_res.headers.get("cache-control") == "no-store"
            qr_tok = qr_res.json()["qr_token"]

            create_res = await client.post(
                f"{live_tls_base_url}/api/v1/menu",
                headers=mgr_hdrs,
                json={
                    "name": f"M3 Gate Live {uuid4().hex[:6]}",
                    "category": "Main Course",
                    "price": "175.00",
                    "stock_qty": 6,
                    "is_available": True,
                },
            )
            assert create_res.status_code == 201
            created_item_id = create_res.json()["id"]

            # Day 21 explicit null guard
            null_res = await client.patch(
                f"{live_tls_base_url}/api/v1/menu/{created_item_id}",
                headers=mgr_hdrs,
                json={"name": None},
            )
            assert null_res.status_code == 422

            ws_chef = await websockets.connect(
                f"{wss_base}/ws?token={chef_sess['access_token']}&channels=kds&client_id=m3-c",
                ssl=tls_ctx,
                origin="https://localhost",  # type: ignore[arg-type]
                open_timeout=10,
                ping_interval=None,
            )
            ws_waiter = await websockets.connect(
                f"{wss_base}/ws?token={waiter_sess['access_token']}"
                "&channels=tables,kds&client_id=m3-w",
                ssl=tls_ctx,
                origin="https://localhost",  # type: ignore[arg-type]
                open_timeout=10,
                ping_interval=None,
            )
            ws_aegean = await websockets.connect(
                f"{wss_base}/ws?token={aegean_sess['access_token']}"
                "&channels=tables,kds&client_id=m3-a",
                ssl=tls_ctx,
                origin="https://localhost",  # type: ignore[arg-type]
                open_timeout=10,
                ping_interval=None,
            )
            ws_sockets = [ws_chef, ws_waiter, ws_aegean]
            for sock in ws_sockets:
                assert json.loads(await asyncio.wait_for(sock.recv(), timeout=5.0))["type"] == (
                    "connected"
                )

            # US-1 Waiter + US-3 QR Orders
            w_ord = await client.post(
                f"{live_tls_base_url}/api/v1/orders",
                headers={**waiter_hdrs, "Idempotency-Key": str(uuid4())},
                json={
                    "table_id": table["id"],
                    "items": [{"menu_item_id": created_item_id, "quantity": 1}],
                },
            )
            q_ord = await client.post(
                f"{live_tls_base_url}/api/v1/qr/{qr_tok}/orders",
                headers={"Idempotency-Key": str(uuid4())},
                json={"items": [{"menu_item_id": created_item_id, "quantity": 1}]},
            )
            assert w_ord.status_code == 201 and q_ord.status_code == 201
            open_order_ids = [w_ord.json()["order_id"], q_ord.json()["order_id"]]

            # US-2 Chef KDS -> Ready -> Waiter Delivered
            for oid in list(open_order_ids):
                await _recv_matching_ws_event(
                    ws_chef,
                    lambda m, target=oid: m.get("event") == "new_order"
                    and m.get("order_id") == target,
                )
                assert (
                    await client.patch(
                        f"{live_tls_base_url}/api/v1/orders/{oid}/ready", headers=chef_hdrs
                    )
                ).status_code == 200
                await _recv_matching_ws_event(
                    ws_waiter,
                    lambda m, target=oid: m.get("event") == "order_ready"
                    and m.get("order_id") == target,
                )
                assert (
                    await client.patch(
                        f"{live_tls_base_url}/api/v1/orders/{oid}/delivered", headers=waiter_hdrs
                    )
                ).status_code == 200

            # US-4 Cashier Close Bill -> Empty (Green)
            close_res = await client.post(
                f"{live_tls_base_url}/api/v1/bills/close",
                headers=cashier_hdrs,
                json={"table_id": table["id"], "payment_method": "cash"},
            )
            assert close_res.status_code == 201
            open_order_ids.clear()
            await _recv_matching_ws_event(
                ws_waiter,
                lambda m: m.get("event") == "table_status_changed"
                and m.get("table_id") == table["id"]
                and m.get("status") == "empty",
            )

            # US-5 Manager Revenue & Audit Log + zero Aegean leakage
            today_str = datetime.now(UTC).date().isoformat()
            rev_res = await client.get(
                f"{live_tls_base_url}/api/v1/reports/revenue?from={today_str}&to={today_str}",
                headers=mgr_hdrs,
            )
            assert rev_res.status_code == 200
            audit_res = await client.get(
                f"{live_tls_base_url}/api/v1/audit-logs?action=BILL_CLOSED&limit=10",
                headers=mgr_hdrs,
            )
            assert audit_res.status_code == 200 and len(audit_res.json()["items"]) >= 1
            assert await _drain_ws_events(ws_aegean, wait_seconds=0.25) == []
        finally:
            if sessions_to_logout:
                waiter_auth = {"Authorization": f"Bearer {sessions_to_logout[0][0]}"}
                for oid in open_order_ids:
                    await client.patch(
                        f"{live_tls_base_url}/api/v1/orders/{oid}/cancel",
                        headers=waiter_auth,
                        json={"reason": "M3 Gate teardown"},
                    )
            if created_item_id is not None and len(sessions_to_logout) >= 4:
                mgr_auth = {"Authorization": f"Bearer {sessions_to_logout[3][0]}"}
                await client.patch(
                    f"{live_tls_base_url}/api/v1/menu/{created_item_id}",
                    headers=mgr_auth,
                    json={"is_available": False},
                )
                await client.patch(
                    f"{live_tls_base_url}/api/v1/menu/{created_item_id}/stock",
                    headers=mgr_auth,
                    json={"stock_qty": 0, "reason": "M3 Gate teardown"},
                )
            for sock in ws_sockets:
                await sock.close()
            for access_tok, refresh_tok in sessions_to_logout:
                await client.post(
                    f"{live_tls_base_url}/api/v1/auth/logout",
                    headers={"Authorization": f"Bearer {access_tok}"},
                    json={"refresh_token": refresh_tok},
                )
