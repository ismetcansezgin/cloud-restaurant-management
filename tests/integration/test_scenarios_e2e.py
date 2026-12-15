"""Day 13 Milestone 2 Gate end-to-end backend Scenarios 1 & 2 integration suite.

Exercises Waiter + Customer QR ordering -> `stock-worker` ledger -> KDS FIFO & WSS
events (< 1s) -> Mark Ready -> Mark Delivered -> Cashier Close Bill (Main + Alt Flows
A & B) -> Printable Receipt/History -> Manager Revenue Report & Compliance Audit Logs
against:
1. Isolated Alembic-migrated PostgreSQL 16 (`restaurant_app` RLS enforced).
2. Live Docker Compose TLS 1.3 Nginx gateway + WSS `/ws` (`realtime-gateway`) stack.
"""

from __future__ import annotations

import asyncio
import json
import ssl
import time
from collections.abc import Callable
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from urllib.parse import urlparse
from uuid import UUID, uuid4

import httpx
import pytest
import websockets
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis, IsolatedTestDB
from tests.integration.test_concurrent_stock_and_rls import load_service_modules
from tests.unit.test_stock_worker_day10 import _load_worker_module

from shared.audit import AuditAction
from shared.models import (
    AuditLog,
    Bill,
    MenuItem,
    Order,
    OrderSource,
    OrderStatus,
    RestaurantTable,
    StockLedger,
    TableStatus,
    Tenant,
)
from shared.redis_client import kds_channel, tables_channel

MONEY_QUANT = Decimal("0.01")


def _money_str(value: Decimal | str) -> str:
    parsed = value if isinstance(value, Decimal) else Decimal(str(value))
    return f"{parsed.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP):.2f}"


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
        pytest.skip(f"LIVE_TLS_BASE_URL must use https://, got {live_tls_base_url!r}")
    return f"wss://{parsed.netloc}"


async def _await_ws_event(
    ws: Any,
    predicate: Callable[[dict[str, Any]], bool],
    *,
    max_wait_seconds: float = 1.0,
    description: str = "matching WebSocket event",
) -> tuple[dict[str, Any], float]:
    """Wait up to `max_wait_seconds` for a WS JSON frame satisfying `predicate`."""
    started = time.perf_counter()
    deadline = started + max_wait_seconds
    seen: list[dict[str, Any]] = []
    while True:
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            raise AssertionError(
                f"Timed out after {max_wait_seconds:.2f}s waiting for {description}; seen={seen}"
            )
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
        except TimeoutError as exc:
            raise AssertionError(
                f"Timed out after {max_wait_seconds:.2f}s waiting for {description}; seen={seen}"
            ) from exc

        frame = json.loads(raw)
        seen.append(frame)
        if predicate(frame):
            return frame, time.perf_counter() - started


@pytest.mark.asyncio
async def test_scenarios_1_and_2_full_backend_e2e_isolated_postgres(
    seeded_isolated_db: IsolatedTestDB,
    fake_redis: InMemoryRedis,
) -> None:
    """Exercise full Waiter + QR -> Worker -> KDS -> Close Bill -> Revenue E2E."""
    auth_cfg_cls, create_auth_app = load_service_modules("auth-service", "AuthServiceSettings")
    menu_cfg_cls, create_menu_app = load_service_modules(
        "menu-stock-service", "MenuStockServiceSettings"
    )
    order_cfg_cls, create_order_app = load_service_modules("order-service", "OrderServiceSettings")
    bill_cfg_cls, create_bill_app = load_service_modules(
        "billing-reports-service", "BillingReportsServiceSettings"
    )
    worker_mod = _load_worker_module()

    cfg_kwargs = {"jwt_secret_key": TEST_JWT_SECRET, "qr_token_secret_key": TEST_QR_SECRET}
    auth_app = create_auth_app(
        auth_cfg_cls(**cfg_kwargs),
        redis_client=fake_redis,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )
    menu_app = create_menu_app(
        menu_cfg_cls(**cfg_kwargs),
        redis_client=fake_redis,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )
    order_app = create_order_app(
        order_cfg_cls(**cfg_kwargs),
        redis_client=fake_redis,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )
    billing_app = create_bill_app(
        bill_cfg_cls(**cfg_kwargs),
        redis_client=fake_redis,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )

    async with seeded_isolated_db.admin_session_factory() as admin_session:
        bistro = (
            await admin_session.execute(select(Tenant).where(Tenant.slug == "bistro-istanbul"))
        ).scalar_one()

    async with seeded_isolated_db.tenant_session(bistro.id) as session:
        table = (
            await session.execute(
                select(RestaurantTable).order_by(RestaurantTable.table_number.asc())
            )
        ).scalars().first()
        menu_items = list(
            (
                await session.execute(
                    select(MenuItem)
                    .where(MenuItem.is_available.is_(True), MenuItem.stock_qty >= 8)
                    .order_by(MenuItem.price.desc(), MenuItem.name.asc())
                )
            )
            .scalars()
            .all()
        )
        assert table is not None and len(menu_items) >= 2
        table.status = TableStatus.EMPTY.value
        item_a, item_b = menu_items[0], menu_items[1]
        starting_stock_a, starting_stock_b = item_a.stock_qty, item_b.stock_qty

    async with (
        AsyncClient(transport=ASGITransport(app=auth_app), base_url="http://auth") as auth_c,
        AsyncClient(transport=ASGITransport(app=menu_app), base_url="http://menu") as menu_c,
        AsyncClient(transport=ASGITransport(app=order_app), base_url="http://order") as order_c,
        AsyncClient(transport=ASGITransport(app=billing_app), base_url="http://bill") as bill_c,
    ):

        async def _login(email: str) -> dict[str, str]:
            res = await auth_c.post(
                "/api/v1/auth/login",
                json={
                    "tenant_slug": "bistro-istanbul",
                    "email": email,
                    "password": "DemoPass123!",
                },
            )
            assert res.status_code == 200, res.text
            return {"Authorization": f"Bearer {res.json()['access_token']}"}

        mgr_h = await _login("manager@bistro.local")
        waiter_h = await _login("waiter@bistro.local")
        chef_h = await _login("chef@bistro.local")
        cashier_h = await _login("cashier@bistro.local")

        # 1. Manager issues table QR token -> Customer loads safe menu
        qr_res = await menu_c.get(f"/api/v1/tables/{table.id}/qr-token", headers=mgr_h)
        assert qr_res.status_code == 200, qr_res.text
        qr_token = qr_res.json()["qr_token"]

        qr_menu = await order_c.get(f"/api/v1/qr/{qr_token}/menu")
        assert qr_menu.status_code == 200, qr_menu.text
        for entry in qr_menu.json()["items"]:
            assert "stock_qty" not in entry and "is_available" not in entry

        # 2. Waiter creates Order 1 & Customer QR creates Order 2 (with NFR-8 replay)
        waiter_order_res = await order_c.post(
            "/api/v1/orders",
            headers={**waiter_h, "Idempotency-Key": str(uuid4())},
            json={
                "table_id": str(table.id),
                "items": [{"menu_item_id": str(item_a.id), "quantity": 2}],
            },
        )
        assert waiter_order_res.status_code == 201, waiter_order_res.text
        waiter_order = waiter_order_res.json()
        waiter_order_id = waiter_order["order_id"]
        assert waiter_order["source"] == OrderSource.WAITER.value

        qr_idem = str(uuid4())
        qr_payload = {"items": [{"menu_item_id": str(item_b.id), "quantity": 1, "notes": "Hot"}]}
        qr_order_res = await order_c.post(
            f"/api/v1/qr/{qr_token}/orders",
            headers={"Idempotency-Key": qr_idem},
            json=qr_payload,
        )
        assert qr_order_res.status_code == 201, qr_order_res.text
        qr_order = qr_order_res.json()
        qr_order_id = qr_order["order_id"]
        assert qr_order["source"] == OrderSource.QR.value
        assert qr_order["message"] == "Your order has been sent to the kitchen"

        replay = await order_c.post(
            f"/api/v1/qr/{qr_token}/orders",
            headers={"Idempotency-Key": qr_idem},
            json=qr_payload,
        )
        assert replay.status_code == 201 and replay.json()["order_id"] == qr_order_id

        # 3. StockWorker drains both ledger jobs and emits stock_updated
        worker = worker_mod.StockWorker(seeded_isolated_db.app_session_factory, fake_redis)
        assert await worker.pop_and_process_once() is True
        assert await worker.pop_and_process_once() is True
        assert await worker.pop_and_process_once() is False

        # 4. Chef reads KDS FIFO queue & transitions Waiter order -> ready
        kds_res = await order_c.get("/api/v1/orders/kds", headers=chef_h)
        assert kds_res.status_code == 200
        kds_ids = [o["order_id"] for o in kds_res.json()["orders"]]
        assert kds_ids.index(waiter_order_id) < kds_ids.index(qr_order_id)

        assert (
            await order_c.patch(f"/api/v1/orders/{waiter_order_id}/preparing", headers=chef_h)
        ).status_code == 200
        assert (
            await order_c.patch(f"/api/v1/orders/{waiter_order_id}/ready", headers=chef_h)
        ).status_code == 200

        # 5. Alt Flow A (409 unready QR order) & Alt Flow B (403 non-cashier close)
        alt_a = await bill_c.post(
            "/api/v1/bills/close",
            headers=cashier_h,
            json={"table_id": str(table.id), "payment_method": "card"},
        )
        assert alt_a.status_code == 409
        assert qr_order_id in alt_a.json()["blocking_order_ids"]

        for non_cashier_h in (waiter_h, chef_h):
            alt_b = await bill_c.post(
                "/api/v1/bills/close",
                headers=non_cashier_h,
                json={"table_id": str(table.id), "payment_method": "cash"},
            )
            assert alt_b.status_code == 403

        # 6. Chef prepares & readies QR order -> Customer poll reflects ready -> Waiter delivers
        assert (
            await order_c.patch(f"/api/v1/orders/{qr_order_id}/preparing", headers=chef_h)
        ).status_code == 200
        ready_qr = await order_c.patch(f"/api/v1/orders/{qr_order_id}/ready", headers=chef_h)
        assert ready_qr.status_code == 200
        assert ready_qr.json()["table_status"] == TableStatus.OCCUPIED.value

        poll_res = await order_c.get(f"/api/v1/qr/{qr_token}/orders/{qr_order_id}")
        assert poll_res.status_code == 200
        assert poll_res.json()["status"] == OrderStatus.READY.value

        for oid in (waiter_order_id, qr_order_id):
            deliv = await order_c.patch(f"/api/v1/orders/{oid}/delivered", headers=waiter_h)
            assert deliv.status_code == 200

        # 7. Cashier previews & closes bill (Scenario 2 Main Flow)
        preview = await bill_c.get(f"/api/v1/bills/table/{table.id}", headers=cashier_h)
        assert preview.status_code == 200 and preview.json()["can_close"] is True

        close_res = await bill_c.post(
            "/api/v1/bills/close",
            headers=cashier_h,
            json={"table_id": str(table.id), "payment_method": "card"},
        )
        assert close_res.status_code == 201, close_res.text
        closed_bill = close_res.json()
        bill_id = closed_bill["bill_id"]
        assert set(closed_bill["closed_order_ids"]) == {waiter_order_id, qr_order_id}

        expected_subtotal = Decimal(waiter_order["subtotal"]) + Decimal(qr_order["subtotal"])
        assert closed_bill["subtotal"] == _money_str(expected_subtotal)

        receipt = await bill_c.get(f"/api/v1/bills/{bill_id}", headers=cashier_h)
        assert receipt.status_code == 200 and receipt.json()["bill_id"] == bill_id

        bill_day = closed_bill["closed_at"][:10]
        hist = await bill_c.get(
            f"/api/v1/bills/history?from={bill_day}&to={bill_day}",
            headers=cashier_h,
        )
        assert hist.status_code == 200
        assert any(row["bill_id"] == bill_id for row in hist.json()["items"])

        # 8. Manager revenue report & audit logs match Scenario 1 & 2 exact figures
        rev = await bill_c.get(
            f"/api/v1/reports/revenue?from={bill_day}&to={bill_day}",
            headers=mgr_h,
        )
        assert rev.status_code == 200, rev.text
        rev_summary = rev.json()["summary"]
        assert rev_summary["closed_bill_count"] == 1
        assert rev_summary["total_revenue"] == closed_bill["grand_total"]
        assert rev_summary["payment_breakdown"]["card"] == closed_bill["grand_total"]
        assert rev_summary["payment_breakdown"]["cash"] == "0.00"

        audit_res = await menu_c.get("/api/v1/audit-logs", params={"limit": 100}, headers=mgr_h)
        assert audit_res.status_code == 200
        actions = {row["action"] for row in audit_res.json()["items"]}
        assert {
            AuditAction.ORDER_CREATED.value,
            AuditAction.ORDER_READY.value,
            AuditAction.ORDER_DELIVERED.value,
            AuditAction.BILL_CLOSED.value,
        }.issubset(actions)

    # 9. Verify persisted database & Redis state
    async with seeded_isolated_db.tenant_session(bistro.id) as verify_s:
        db_item_a = (
            await verify_s.execute(select(MenuItem).where(MenuItem.id == item_a.id))
        ).scalar_one()
        db_item_b = (
            await verify_s.execute(select(MenuItem).where(MenuItem.id == item_b.id))
        ).scalar_one()
        assert db_item_a.stock_qty == starting_stock_a - 2
        assert db_item_b.stock_qty == starting_stock_b - 1

        ledgers = (await verify_s.execute(select(StockLedger))).scalars().all()
        assert len(ledgers) == 2

        db_orders = (
            await verify_s.execute(
                select(Order).where(Order.id.in_((UUID(waiter_order_id), UUID(qr_order_id))))
            )
        ).scalars().all()
        assert all(
            o.status == OrderStatus.PAID.value and str(o.bill_id) == bill_id
            for o in db_orders
        )

        db_table = (
            await verify_s.execute(select(RestaurantTable).where(RestaurantTable.id == table.id))
        ).scalar_one()
        assert db_table.status == TableStatus.EMPTY.value

        assert len((await verify_s.execute(select(Bill))).scalars().all()) == 1
        qr_audit = (
            await verify_s.execute(
                select(AuditLog).where(
                    AuditLog.entity_id == UUID(qr_order_id),
                    AuditLog.action == AuditAction.ORDER_CREATED.value,
                )
            )
        ).scalar_one()
        assert qr_audit.user_id is None

    kds_events = [
        json.loads(raw)["event"] for ch, raw in fake_redis.published if ch == kds_channel(bistro.id)
    ]
    assert kds_events.count("new_order") == 2 and kds_events.count("order_ready") == 2
    table_events = [
        json.loads(raw) for ch, raw in fake_redis.published if ch == tables_channel(bistro.id)
    ]
    assert [e["status"] for e in table_events if e["event"] == "table_status_changed"] == [
        TableStatus.AWAITING_ORDER.value,
        TableStatus.AWAITING_ORDER.value,
        TableStatus.OCCUPIED.value,
        TableStatus.EMPTY.value,
    ]


@pytest.mark.asyncio
async def test_live_tls_scenarios_1_and_2_with_kds_ws_and_revenue_e2e(
    live_tls_base_url: str,
) -> None:
    """Exercise Scenarios 1 & 2 over live HTTPS TLS 1.3 + live WSS `/ws` + live stock-worker."""
    wss_base = _to_wss_base_url(live_tls_base_url)
    tls_ctx = _strict_tls13_context()

    async with httpx.AsyncClient(verify=False, timeout=15.0) as client:
        try:
            health = await client.get(f"{live_tls_base_url}/api/v1/orders/readyz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live Docker Compose gateway unreachable at {live_tls_base_url}: {exc}")
        assert health.status_code == 200

        async def _login(email: str) -> tuple[dict[str, str], str, str]:
            res = await client.post(
                f"{live_tls_base_url}/api/v1/auth/login",
                json={
                    "tenant_slug": "bistro-istanbul",
                    "email": email,
                    "password": "DemoPass123!",
                },
            )
            assert res.status_code == 200, res.text
            body = res.json()
            tok = str(body["access_token"])
            return {"Authorization": f"Bearer {tok}"}, tok, str(body["user"]["tenant_id"])

        mgr_h, _, tenant_id = await _login("manager@bistro.local")
        waiter_h, waiter_tok, _ = await _login("waiter@bistro.local")
        chef_h, chef_tok, _ = await _login("chef@bistro.local")
        cashier_h, _, _ = await _login("cashier@bistro.local")

        # Dedicated table + dedicated menu item so sibling live tests never collide
        existing_tables = await client.get(f"{live_tls_base_url}/api/v1/tables", headers=mgr_h)
        assert existing_tables.status_code == 200
        next_table_num = max(t["table_number"] for t in existing_tables.json()["items"]) + 10
        tbl_res = await client.post(
            f"{live_tls_base_url}/api/v1/tables",
            headers=mgr_h,
            json={"table_number": next_table_num, "name": f"M2 E2E Table {next_table_num}"},
        )
        assert tbl_res.status_code == 201, tbl_res.text
        table_id = tbl_res.json()["id"]

        dish_res = await client.post(
            f"{live_tls_base_url}/api/v1/menu",
            headers=mgr_h,
            json={
                "name": f"M2 Gate Iskender {uuid4().hex[:6]}",
                "category": "Main Course",
                "description": "Live M2 E2E verification item",
                "price": "150.00",
                "stock_qty": 20,
                "is_available": True,
            },
        )
        assert dish_res.status_code == 201, dish_res.text
        dish_id = dish_res.json()["id"]

        qr_tok_res = await client.get(
            f"{live_tls_base_url}/api/v1/tables/{table_id}/qr-token",
            headers=mgr_h,
        )
        assert qr_tok_res.status_code == 200
        qr_token = qr_tok_res.json()["qr_token"]

        qr_menu_res = await client.get(f"{live_tls_base_url}/api/v1/qr/{qr_token}/menu")
        assert qr_menu_res.status_code == 200
        assert any(i["id"] == dish_id for i in qr_menu_res.json()["items"])

        chef_ws = await websockets.connect(
            f"{wss_base}/ws?token={chef_tok}&channels=kds",
            ssl=tls_ctx,
            open_timeout=10,
            ping_interval=None,
        )
        waiter_ws = await websockets.connect(
            f"{wss_base}/ws?token={waiter_tok}&channels=tables,kds",
            ssl=tls_ctx,
            open_timeout=10,
            ping_interval=None,
        )
        try:
            chef_hello = json.loads(await asyncio.wait_for(chef_ws.recv(), timeout=5.0))
            assert chef_hello["type"] == "connected"
            waiter_hello = json.loads(await asyncio.wait_for(waiter_ws.recv(), timeout=5.0))
            assert waiter_hello["type"] == "connected"

            # Waiter + QR orders -> WSS new_order & table awaiting_order under 1s
            w_res = await client.post(
                f"{live_tls_base_url}/api/v1/orders",
                headers={**waiter_h, "Idempotency-Key": str(uuid4())},
                json={"table_id": table_id, "items": [{"menu_item_id": dish_id, "quantity": 1}]},
            )
            assert w_res.status_code == 201, w_res.text
            w_order_id = w_res.json()["order_id"]

            _, latency = await _await_ws_event(
                chef_ws,
                lambda f: f.get("event") == "new_order" and f.get("order_id") == w_order_id,
                description="Chef WSS new_order (waiter)",
            )
            assert latency < 1.0

            q_res = await client.post(
                f"{live_tls_base_url}/api/v1/qr/{qr_token}/orders",
                headers={"Idempotency-Key": str(uuid4())},
                json={"items": [{"menu_item_id": dish_id, "quantity": 2}]},
            )
            assert q_res.status_code == 201, q_res.text
            q_order_id = q_res.json()["order_id"]

            _, latency = await _await_ws_event(
                chef_ws,
                lambda f: f.get("event") == "new_order" and f.get("order_id") == q_order_id,
                description="Chef WSS new_order (qr)",
            )
            assert latency < 1.0

            _, latency = await _await_ws_event(
                waiter_ws,
                lambda f: (
                    f.get("event") == "table_status_changed"
                    and f.get("table_id") == table_id
                    and f.get("status") == TableStatus.AWAITING_ORDER.value
                ),
                description="Waiter WSS table awaiting_order",
            )
            assert latency < 1.0

            # Alt Flow A (409) & Alt Flow B (403) before marking ready
            assert (
                await client.post(
                    f"{live_tls_base_url}/api/v1/bills/close",
                    headers=cashier_h,
                    json={"table_id": table_id, "payment_method": "cash"},
                )
            ).status_code == 409
            assert (
                await client.post(
                    f"{live_tls_base_url}/api/v1/bills/close",
                    headers=waiter_h,
                    json={"table_id": table_id, "payment_method": "cash"},
                )
            ).status_code == 403

            # Chef marks both ready -> Waiter receives order_ready + table occupied < 1s
            for oid in (w_order_id, q_order_id):
                assert (
                    await client.patch(
                        f"{live_tls_base_url}/api/v1/orders/{oid}/ready",
                        headers=chef_h,
                    )
                ).status_code == 200
                _, ready_latency = await _await_ws_event(
                    waiter_ws,
                    lambda f, target_id=oid: (
                        f.get("event") == "order_ready" and f.get("order_id") == target_id
                    ),
                    description=f"Waiter WSS order_ready ({oid})",
                )
                assert ready_latency < 1.0

            _, occ_latency = await _await_ws_event(
                waiter_ws,
                lambda f: (
                    f.get("event") == "table_status_changed"
                    and f.get("table_id") == table_id
                    and f.get("status") == TableStatus.OCCUPIED.value
                ),
                description="Waiter WSS table occupied",
            )
            assert occ_latency < 1.0

            qr_poll = await client.get(
                f"{live_tls_base_url}/api/v1/qr/{qr_token}/orders/{q_order_id}"
            )
            assert qr_poll.status_code == 200
            assert qr_poll.json()["status"] == OrderStatus.READY.value

            # Mark delivered -> Close bill -> WSS empty < 1s -> Revenue & audit match
            for oid in (w_order_id, q_order_id):
                assert (
                    await client.patch(
                        f"{live_tls_base_url}/api/v1/orders/{oid}/delivered",
                        headers=waiter_h,
                    )
                ).status_code == 200

            rev_before_res = await client.get(
                f"{live_tls_base_url}/api/v1/reports/revenue",
                headers=mgr_h,
            )
            assert rev_before_res.status_code == 200
            before_summary = rev_before_res.json()["summary"]

            close_res = await client.post(
                f"{live_tls_base_url}/api/v1/bills/close",
                headers=cashier_h,
                json={"table_id": table_id, "payment_method": "cash"},
            )
            assert close_res.status_code == 201, close_res.text
            bill = close_res.json()
            assert bill["subtotal"] == "450.00"
            assert bill["tenant_id"] == tenant_id

            _, empty_latency = await _await_ws_event(
                waiter_ws,
                lambda f: (
                    f.get("event") == "table_status_changed"
                    and f.get("table_id") == table_id
                    and f.get("status") == TableStatus.EMPTY.value
                ),
                description="Waiter WSS table empty after close bill",
            )
            assert empty_latency < 1.0

            bill_day = bill["closed_at"][:10]
            rev_after_res = await client.get(
                f"{live_tls_base_url}/api/v1/reports/revenue?from={bill_day}&to={bill_day}",
                headers=mgr_h,
            )
            assert rev_after_res.status_code == 200
            after_summary = rev_after_res.json()["summary"]
            assert after_summary["closed_bill_count"] >= before_summary["closed_bill_count"] + 1
            delta_rev = Decimal(after_summary["total_revenue"]) - Decimal(
                before_summary["total_revenue"]
            )
            assert _money_str(delta_rev) == bill["grand_total"]

            audit_res = await client.get(
                f"{live_tls_base_url}/api/v1/audit-logs",
                params={"action": "BILL_CLOSED", "limit": 50},
                headers=mgr_h,
            )
            assert audit_res.status_code == 200
            assert any(row["entity_id"] == bill["bill_id"] for row in audit_res.json()["items"])
        finally:
            await chef_ws.close()
            await waiter_ws.close()
