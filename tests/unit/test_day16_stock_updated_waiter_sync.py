"""Day 16 offline unit tests for live `stock_updated` -> Waiter menu availability sync.

Covers `@Nizco07` Day 16 deliverable (`docs/IMPLEMENTATION_PLAN.md`):
- `GET /api/v1/menu` returns `Cache-Control: no-store`.
- `POST /api/v1/menu`, `PATCH /api/v1/menu/{id}`, and `PATCH /api/v1/menu/{id}/stock`
  strictly commit DB changes before invalidating Redis cache and publishing `stock_updated`.
- Manager `PATCH /api/v1/menu/{id}/stock` AND `PATCH /api/v1/menu/{id}` (`is_available` toggle)
  deliver canonical `stock_updated` events through `realtime-gateway` to Waiter & Manager
  WebSockets in `< 1 s`, while excluding Cashier, Chef, and other tenants.
- `StockWorker.execute_job()` and `order-service` `PATCH /api/v1/orders/{id}/cancel`
  deliver `stock_updated` events through `realtime-gateway` to Waiter sockets and invalidate
  the Redis menu cache.
- Frontend Waiter Order Drawer hooks/utilities match `stock_updated` and `Cache-Control` contracts.
"""

from __future__ import annotations

import asyncio
import importlib
import sys
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import UUID, uuid4

import jwt
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET
from tests.unit.test_menu_stock_day07 import _InMemoryMenuTableSession
from tests.unit.test_order_day10_kds_cancel import _InMemoryKdsSession
from tests.unit.test_realtime_gateway_day09 import FakePubSubRedis
from tests.unit.test_stock_worker_day10 import _load_worker_module, _make_session_factory

from shared.models import (
    MenuItem,
    Order,
    OrderItem,
    OrderSource,
    OrderStatus,
    RestaurantTable,
    TableStatus,
    Tenant,
)
from shared.redis_client import menu_cache_key

ROOT_DIR = Path(__file__).resolve().parents[2]


def _load_service(service_dir: str, settings_attr: str) -> tuple[ModuleType, ModuleType, type[Any]]:
    service_path = ROOT_DIR / "services" / service_dir
    for name in [k for k in sys.modules if k == "app" or k.startswith("app.")]:
        sys.modules.pop(name, None)
    sys.path.insert(0, str(service_path))
    try:
        config_mod = importlib.import_module("app.config")
        main_mod = importlib.import_module("app.main")
        settings_cls = getattr(config_mod, settings_attr)
        return config_mod, main_mod, settings_cls
    finally:
        if sys.path and sys.path[0] == str(service_path):
            sys.path.pop(0)


def _make_jwt(*, tenant_id: UUID, role: str, user_id: UUID | None = None) -> str:
    now = datetime.now(UTC)
    payload = {
        "sub": str(user_id or uuid4()),
        "tenant_id": str(tenant_id),
        "role": role,
        "type": "access",
        "jti": str(uuid4()),
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=15)).timestamp()),
    }
    return jwt.encode(payload, TEST_JWT_SECRET, algorithm="HS256")


def _drain_events_until_pong(ws: Any) -> list[dict[str, Any]]:
    ws.send_json({"type": "ping"})
    events: list[dict[str, Any]] = []
    while True:
        msg = ws.receive_json()
        if msg.get("type") == "pong":
            return events
        events.append(msg)


class _OrderingSession(_InMemoryMenuTableSession):
    """Session double recording `commit()` calls in an external operation trace."""

    def __init__(
        self,
        tenants: list[Tenant],
        items: list[MenuItem],
        tables: list[RestaurantTable],
        trace: list[str],
    ) -> None:
        super().__init__(tenants, items, tables)
        self._trace = trace

    async def commit(self) -> None:
        self._trace.append("db_commit")


class _OrderingRedis(FakePubSubRedis):
    """FakePubSubRedis recording cache `delete()` and Pub/Sub `publish()` order."""

    def __init__(self, trace: list[str]) -> None:
        super().__init__(healthy=True)
        self._trace = trace

    async def delete(self, *keys: str) -> int:
        self._trace.append("redis_delete")
        return await super().delete(*keys)

    async def publish(self, channel: str, message: str) -> int:
        self._trace.append("redis_publish")
        return await super().publish(channel, message)


def test_menu_no_store_header_and_strict_post_commit_cache_and_event_ordering() -> None:
    """Writes must commit before invalidating Redis cache and publishing `stock_updated`."""
    trace: list[str] = []
    now = datetime.now(UTC)
    tenant_a = Tenant(id=uuid4(), slug="bistro", name="Bistro", currency="TRY", is_active=True)
    item = MenuItem(
        id=uuid4(),
        tenant_id=tenant_a.id,
        name="Adana Kebap",
        category="Main Course",
        description="Charcoal lamb kebab",
        price=Decimal("180.00"),
        stock_qty=10,
        is_available=True,
        created_at=now,
        updated_at=now,
    )
    session = _OrderingSession([tenant_a], [item], [], trace)
    redis = _OrderingRedis(trace)

    _, menu_main, menu_settings_cls = _load_service(
        "menu-stock-service", "MenuStockServiceSettings"
    )
    menu_settings = menu_settings_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    menu_app = menu_main.create_app(
        menu_settings,
        redis_client=redis,
        db_session_factory=lambda: session,
    )

    mgr_headers = {"Authorization": f"Bearer {_make_jwt(tenant_id=tenant_a.id, role='manager')}"}
    waiter_headers = {"Authorization": f"Bearer {_make_jwt(tenant_id=tenant_a.id, role='waiter')}"}

    with TestClient(menu_app) as client:
        # GET /api/v1/menu returns Cache-Control: no-store
        list_res = client.get("/api/v1/menu", headers=waiter_headers)
        assert list_res.status_code == 200
        assert list_res.headers.get("cache-control") == "no-store"
        assert menu_cache_key(tenant_a.id) in redis.store

        # POST /api/v1/menu commits before invalidating cache
        trace.clear()
        create_res = client.post(
            "/api/v1/menu",
            headers=mgr_headers,
            json={
                "name": "Mercimek Corbasi",
                "category": "Soup",
                "price": "85.00",
                "stock_qty": 12,
                "is_available": True,
            },
        )
        assert create_res.status_code == 201
        assert trace == ["db_commit", "redis_delete"]

        # PATCH /api/v1/menu/{id} without availability change: commit -> delete (no publish)
        created_id = create_res.json()["id"]
        trace.clear()
        patch_price = client.patch(
            f"/api/v1/menu/{created_id}",
            headers=mgr_headers,
            json={"price": "95.00"},
        )
        assert patch_price.status_code == 200
        assert trace == ["db_commit", "redis_delete"]

        # PATCH /api/v1/menu/{id} toggling is_available: commit -> delete -> publish
        trace.clear()
        patch_avail = client.patch(
            f"/api/v1/menu/{created_id}",
            headers=mgr_headers,
            json={"is_available": False},
        )
        assert patch_avail.status_code == 200
        assert trace == ["db_commit", "redis_delete", "redis_publish"]

        # PATCH /api/v1/menu/{id}/stock: commit -> delete -> publish
        trace.clear()
        patch_stock = client.patch(
            f"/api/v1/menu/{item.id}/stock",
            headers=mgr_headers,
            json={"stock_qty": 0, "reason": "Kitchen 86"},
        )
        assert patch_stock.status_code == 200
        assert trace == ["db_commit", "redis_delete", "redis_publish"]


def test_manager_stock_and_availability_updates_fan_out_to_waiter_ws_rooms() -> None:
    """Manager stock and availability edits reach Waiter tabs in <1s with RBAC/RLS isolation."""
    now = datetime.now(UTC)
    tenant_a = Tenant(id=uuid4(), slug="bistro", name="Bistro", currency="TRY", is_active=True)
    tenant_b = Tenant(id=uuid4(), slug="aegean", name="Aegean", currency="TRY", is_active=True)
    item_a = MenuItem(
        id=uuid4(),
        tenant_id=tenant_a.id,
        name="Adana Kebap",
        category="Main Course",
        description="Charcoal lamb",
        price=Decimal("180.00"),
        stock_qty=5,
        is_available=True,
        created_at=now,
        updated_at=now,
    )
    session = _InMemoryMenuTableSession([tenant_a, tenant_b], [item_a], [])
    redis = FakePubSubRedis(healthy=True)

    _, menu_main, menu_settings_cls = _load_service(
        "menu-stock-service", "MenuStockServiceSettings"
    )
    menu_settings = menu_settings_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    menu_app = menu_main.create_app(
        menu_settings,
        redis_client=redis,
        db_session_factory=lambda: session,
    )

    _, gw_main, gw_settings_cls = _load_service(
        "realtime-gateway", "RealtimeGatewaySettings"
    )
    gw_settings = gw_settings_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        ws_pubsub_poll_timeout_seconds=0.01,
    )
    gw_app = gw_main.create_app(gw_settings, redis_client=redis)

    mgr_tok = _make_jwt(tenant_id=tenant_a.id, role="manager")
    waiter_tok = _make_jwt(tenant_id=tenant_a.id, role="waiter")
    cashier_tok = _make_jwt(tenant_id=tenant_a.id, role="cashier")
    chef_tok = _make_jwt(tenant_id=tenant_a.id, role="chef")
    tenant_b_waiter_tok = _make_jwt(tenant_id=tenant_b.id, role="waiter")

    with TestClient(gw_app) as gw_client:
        with (
            gw_client.websocket_connect(
                f"/ws?token={waiter_tok}&channels=tables,kds&client_id=waiter-tab-1"
            ) as ws_w1,
            gw_client.websocket_connect(
                f"/ws?token={waiter_tok}&channels=tables,kds&client_id=waiter-tab-2"
            ) as ws_w2,
            gw_client.websocket_connect(
                f"/ws?token={mgr_tok}&channels=tables,kds"
            ) as ws_mgr,
            gw_client.websocket_connect(
                f"/ws?token={cashier_tok}&channels=tables,kds"
            ) as ws_cashier,
            gw_client.websocket_connect(
                f"/ws?token={chef_tok}&channels=kds"
            ) as ws_chef,
            gw_client.websocket_connect(
                f"/ws?token={tenant_b_waiter_tok}&channels=tables,kds"
            ) as ws_other_tenant,
        ):
            for sock in (ws_w1, ws_w2, ws_mgr, ws_cashier, ws_chef, ws_other_tenant):
                assert sock.receive_json()["type"] == "connected"

            async def _exercise_menu_updates() -> float:
                t0 = time.perf_counter()
                async with AsyncClient(
                    transport=ASGITransport(app=menu_app), base_url="http://menu"
                ) as menu_client:
                    mgr_hdrs = {"Authorization": f"Bearer {mgr_tok}"}
                    waiter_hdrs = {"Authorization": f"Bearer {waiter_tok}"}

                    # Warm Waiter menu cache first
                    warm = await menu_client.get("/api/v1/menu", headers=waiter_hdrs)
                    assert warm.status_code == 200
                    assert menu_cache_key(tenant_a.id) in redis.store

                    # 1. Manager marks stock = 0 -> sold out
                    r1 = await menu_client.patch(
                        f"/api/v1/menu/{item_a.id}/stock",
                        headers=mgr_hdrs,
                        json={"stock_qty": 0, "reason": "Sold out in kitchen"},
                    )
                    assert r1.status_code == 200
                    assert menu_cache_key(tenant_a.id) not in redis.store

                    # 2. Manager restocks to 4
                    r2 = await menu_client.patch(
                        f"/api/v1/menu/{item_a.id}/stock",
                        headers=mgr_hdrs,
                        json={"stock_qty": 4, "reason": "Prep batch ready"},
                    )
                    assert r2.status_code == 200

                    # 3. Manager toggles is_available = False, then True
                    r3 = await menu_client.patch(
                        f"/api/v1/menu/{item_a.id}",
                        headers=mgr_hdrs,
                        json={"is_available": False},
                    )
                    assert r3.status_code == 200
                    r4 = await menu_client.patch(
                        f"/api/v1/menu/{item_a.id}",
                        headers=mgr_hdrs,
                        json={"is_available": True},
                    )
                    assert r4.status_code == 200

                    # 4. Price-only edit must NOT emit stock_updated
                    r5 = await menu_client.patch(
                        f"/api/v1/menu/{item_a.id}",
                        headers=mgr_hdrs,
                        json={"price": "195.00"},
                    )
                    assert r5.status_code == 200

                await asyncio.sleep(0.05)
                return time.perf_counter() - t0

            assert gw_client.portal is not None
            elapsed = gw_client.portal.call(_exercise_menu_updates)
            assert elapsed < 1.0

            expected_sequence = [
                (0, True),
                (4, False),
                (4, True),
                (4, False),
            ]
            for sock in (ws_w1, ws_w2, ws_mgr):
                events = _drain_events_until_pong(sock)
                assert len(events) == 4
                for ev, (exp_qty, exp_sold_out) in zip(events, expected_sequence, strict=True):
                    assert ev["event"] == "stock_updated"
                    assert ev["tenant_id"] == str(tenant_a.id)
                    assert ev["menu_item_id"] == str(item_a.id)
                    assert ev["stock_qty"] == exp_qty
                    assert ev["is_sold_out"] is exp_sold_out
                    assert isinstance(ev["timestamp"], str) and ev["timestamp"].endswith("Z")

            assert _drain_events_until_pong(ws_cashier) == []
            assert _drain_events_until_pong(ws_chef) == []
            assert _drain_events_until_pong(ws_other_tenant) == []


def test_stock_worker_and_order_cancel_deliver_stock_updated_to_waiter_ws() -> None:
    """StockWorker deductions and order cancellations both push `stock_updated` to Waiter WS."""
    tenant_a = uuid4()
    tenant_b = uuid4()
    table_id = uuid4()
    item_id = uuid4()
    order_id = uuid4()
    now = datetime.now(UTC)

    worker_mod = _load_worker_module()
    worker_factory, _, _, _ = _make_session_factory(item_states={item_id: (0, True)})

    _, order_main, order_settings_cls = _load_service("order-service", "OrderServiceSettings")
    order_settings = order_settings_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )

    table = RestaurantTable(
        id=table_id,
        tenant_id=tenant_a,
        table_number=5,
        name="Table 5",
        capacity=4,
        status=TableStatus.AWAITING_ORDER.value,
        qr_version=1,
        created_at=now,
        updated_at=now,
    )
    menu_item = MenuItem(
        id=item_id,
        tenant_id=tenant_a,
        name="Kuzu Tandir",
        category="Main Course",
        description=None,
        price=Decimal("290.00"),
        stock_qty=0,
        is_available=True,
        created_at=now,
        updated_at=now,
    )
    order = Order(
        id=order_id,
        tenant_id=tenant_a,
        table_id=table_id,
        created_by_user_id=uuid4(),
        source=OrderSource.WAITER.value,
        status=OrderStatus.PENDING.value,
        subtotal=Decimal("580.00"),
        created_at=now,
        updated_at=now,
    )
    order.items = [
        OrderItem(
            id=uuid4(),
            tenant_id=tenant_a,
            order_id=order_id,
            menu_item_id=item_id,
            item_name="Kuzu Tandir",
            quantity=2,
            unit_price=Decimal("290.00"),
            line_total=Decimal("580.00"),
            notes=None,
            created_at=now,
        )
    ]
    kds_session = _InMemoryKdsSession(
        tables=[table],
        menu_items=[menu_item],
        orders=[order],
    )

    redis = FakePubSubRedis(healthy=True)
    order_app = order_main.create_app(
        order_settings,
        redis_client=redis,
        db_session_factory=lambda: kds_session,
    )

    _, gw_main, gw_settings_cls = _load_service(
        "realtime-gateway", "RealtimeGatewaySettings"
    )
    gw_app = gw_main.create_app(
        gw_settings_cls(jwt_secret_key=TEST_JWT_SECRET, ws_pubsub_poll_timeout_seconds=0.01),
        redis_client=redis,
    )

    waiter_tok = _make_jwt(tenant_id=tenant_a, role="waiter")
    other_waiter_tok = _make_jwt(tenant_id=tenant_b, role="waiter")

    with TestClient(gw_app) as gw_client:
        with (
            gw_client.websocket_connect(f"/ws?token={waiter_tok}&channels=tables,kds") as ws_w1,
            gw_client.websocket_connect(f"/ws?token={waiter_tok}&channels=tables,kds") as ws_w2,
            gw_client.websocket_connect(
                f"/ws?token={other_waiter_tok}&channels=tables,kds"
            ) as ws_other,
        ):
            for sock in (ws_w1, ws_w2, ws_other):
                assert sock.receive_json()["type"] == "connected"

            async def _run_worker_and_cancel() -> None:
                await redis.set(menu_cache_key(tenant_a), "stale-menu", ex=300)
                worker = worker_mod.StockWorker(worker_factory, redis)
                job = worker_mod.StockDeductionJob(
                    job_id=uuid4(),
                    tenant_id=tenant_a,
                    order_id=order_id,
                    items=[
                        worker_mod.StockDeductionItem(
                            menu_item_id=item_id,
                            quantity=2,
                            remaining_stock=0,
                        )
                    ],
                )
                await worker.execute_job(job)
                assert menu_cache_key(tenant_a) not in redis.store

                await redis.set(menu_cache_key(tenant_a), "stale-menu-2", ex=300)
                async with AsyncClient(
                    transport=ASGITransport(app=order_app), base_url="http://order"
                ) as order_client:
                    cancel_res = await order_client.patch(
                        f"/api/v1/orders/{order_id}/cancel",
                        headers={"Authorization": f"Bearer {waiter_tok}"},
                        json={"reason": "Customer changed mind"},
                    )
                    assert cancel_res.status_code == 200
                assert menu_cache_key(tenant_a) not in redis.store
                await asyncio.sleep(0.05)

            assert gw_client.portal is not None
            gw_client.portal.call(_run_worker_and_cancel)

            for sock in (ws_w1, ws_w2):
                events = _drain_events_until_pong(sock)
                stock_events = [ev for ev in events if ev.get("event") == "stock_updated"]
                assert len(stock_events) == 2
                assert stock_events[0]["menu_item_id"] == str(item_id)
                assert stock_events[0]["stock_qty"] == 0
                assert stock_events[0]["is_sold_out"] is True

                assert stock_events[1]["menu_item_id"] == str(item_id)
                assert stock_events[1]["stock_qty"] == 2
                assert stock_events[1]["is_sold_out"] is False

            assert _drain_events_until_pong(ws_other) == []


def test_frontend_waiter_stock_updated_contracts_match_backend() -> None:
    """Verify Frontend Waiter WS client, store, hook, and drawer honor `stock_updated`."""
    ws_client_src = (ROOT_DIR / "frontend" / "src" / "lib" / "wsClient.ts").read_text(
        encoding="utf-8"
    )
    realtime_store_src = (
        ROOT_DIR / "frontend" / "src" / "lib" / "realtimeStore.ts"
    ).read_text(encoding="utf-8")
    waiter_order_src = (
        ROOT_DIR / "frontend" / "src" / "lib" / "waiterOrder.ts"
    ).read_text(encoding="utf-8")
    drawer_hook_src = (
        ROOT_DIR / "frontend" / "src" / "hooks" / "useWaiterOrderDrawer.ts"
    ).read_text(encoding="utf-8")
    drawer_ui_src = (
        ROOT_DIR / "frontend" / "src" / "components" / "waiter" / "WaiterOrderDrawer.tsx"
    ).read_text(encoding="utf-8")

    # Role channel subscription & event recognition
    assert 'waiter: ["tables", "kds"]' in ws_client_src
    assert '"stock_updated"' in ws_client_src
    assert 'case "stock_updated":' in realtime_store_src

    # Waiter drawer subscribes to stock_updated, updates menu state, and handles reconnects
    assert 'realtime.subscribe(' in drawer_hook_src
    assert '"stock_updated"' in drawer_hook_src
    assert "applyStockUpdatedToMenu" in drawer_hook_src
    assert "reconnectCount" in drawer_hook_src
    assert "refreshMenu" in drawer_hook_src
    assert "WAITER_SOLD_OUT_MESSAGE" in drawer_hook_src

    # applyStockUpdatedToMenu propagates both sold-out and availability restoration
    assert 'export const WAITER_SOLD_OUT_MESSAGE = "This item is currently sold out"' in (
        waiter_order_src
    )
    assert "const nextIsSoldOut = event.is_sold_out || event.stock_qty <= 0;" in waiter_order_src
    assert "event.stock_qty > 0 ? !event.is_sold_out : current.is_available;" in (
        waiter_order_src
    )

    # Drawer UI disables sold-out buttons and blocks confirm when cart has sold-out conflicts
    assert "data-menu-item-id={item.id}" in drawer_ui_src
    assert 'data-sold-out={soldOut ? "true" : "false"}' in drawer_ui_src
    assert "soldOutConflicts.length === 0" in drawer_ui_src
    assert "Confirm Order" in drawer_ui_src
