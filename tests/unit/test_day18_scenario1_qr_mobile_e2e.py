"""Day 18 offline unit & cross-service contract tests for Scenario 1 QR Mobile E2E.

Covers `@ismetcansezgin` Day 18 deliverable (`docs/IMPLEMENTATION_PLAN.md`):
- Zero-login Customer QR menu & order submission on Table 5 (`GET/POST /api/v1/qr/{token}/*`)
  fans out compact `new_order` (`source="qr"`) to Chef `kds` WebSocket and
  `table_status_changed` (`status="awaiting_order"`, Yellow) to Waiter `tables` WebSocket.
- Idempotent retry with identical `Idempotency-Key` returns the same `order_id` without
  emitting duplicate KDS WebSocket tickets.
- Sold-out item ordering returns HTTP `400` (`"This item is currently sold out"`) with
  `menu_item_id`, without mutating Table 5 or emitting WebSocket events.
- Chef `preparing` -> `ready` status transitions reflect live in Customer QR order status
  polling (`GET /api/v1/qr/{token}/orders/{order_id}`) and emit `order_ready` to Waiter.
- Static source contract checks confirming Mobile QR, KDS, and Waiter UI components wire
  Scenario 1 end-to-end (`400` sold-out handling, `data-order-source`, `data-table-status`).
"""

from __future__ import annotations

import asyncio
import importlib
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET
from tests.unit.test_order_day11_qr import _InMemoryQrSession
from tests.unit.test_realtime_gateway_day09 import FakePubSubRedis

from shared.models import (
    MenuItem,
    RestaurantTable,
    TableStatus,
    Tenant,
    UserRole,
)
from shared.security import create_access_token, create_qr_token

ROOT_DIR = Path(__file__).resolve().parents[2]


def _load_service(service_dir: str) -> tuple[Any, Any]:
    service_path = ROOT_DIR / "services" / service_dir
    for name in [k for k in sys.modules if k == "app" or k.startswith("app.")]:
        sys.modules.pop(name, None)
    sys.path.insert(0, str(service_path))
    try:
        config_mod = importlib.import_module("app.config")
        main_mod = importlib.import_module("app.main")
        return config_mod, main_mod
    finally:
        if sys.path and sys.path[0] == str(service_path):
            sys.path.pop(0)


def _drain_events_until_pong(ws: Any) -> list[dict[str, Any]]:
    ws.send_json({"type": "ping"})
    events: list[dict[str, Any]] = []
    for _ in range(30):
        frame = ws.receive_json()
        if frame.get("type") == "pong":
            return events
        events.append(frame)
    raise AssertionError("Timed out waiting for pong frame on WebSocket.")


def _build_table5_fixture() -> tuple[Tenant, RestaurantTable, MenuItem, MenuItem]:
    now = datetime.now(UTC)
    tenant = Tenant(
        id=uuid4(),
        slug="bistro-istanbul",
        name="Bistro Istanbul",
        currency="TRY",
        is_active=True,
    )
    table5 = RestaurantTable(
        id=uuid4(),
        tenant_id=tenant.id,
        table_number=5,
        name="Table 5",
        capacity=4,
        status=TableStatus.EMPTY.value,
        qr_version=1,
        created_at=now,
        updated_at=now,
    )
    in_stock = MenuItem(
        id=uuid4(),
        tenant_id=tenant.id,
        name="Adana Kebap",
        category="Main Course",
        description="Charcoal-grilled minced lamb kebab",
        price=Decimal("260.00"),
        stock_qty=10,
        is_available=True,
        created_at=now,
        updated_at=now,
    )
    sold_out = MenuItem(
        id=uuid4(),
        tenant_id=tenant.id,
        name="Chef Special Lamb Shank",
        category="Main Course",
        description="Slow-braised lamb shank",
        price=Decimal("380.00"),
        stock_qty=0,
        is_available=True,
        created_at=now,
        updated_at=now,
    )
    return tenant, table5, in_stock, sold_out


def test_day18_scenario1_qr_order_fans_out_to_kds_and_waiter_table5_yellow() -> None:
    """Scenario 1 offline E2E: QR submit -> KDS new_order + Waiter Table 5 awaiting_order."""
    tenant, table5, in_stock, sold_out = _build_table5_fixture()
    session = _InMemoryQrSession(
        tenants=[tenant],
        tables=[table5],
        menu_items=[in_stock, sold_out],
    )
    shared_redis = FakePubSubRedis(healthy=True)

    order_cfg_mod, order_main_mod = _load_service("order-service")
    order_settings = order_cfg_mod.OrderServiceSettings(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    order_app = order_main_mod.create_app(
        order_settings,
        redis_client=shared_redis,
        db_session_factory=lambda: session,
    )

    gw_cfg_mod, gw_main_mod = _load_service("realtime-gateway")
    gw_app = gw_main_mod.create_app(
        gw_cfg_mod.RealtimeGatewaySettings(
            jwt_secret_key=TEST_JWT_SECRET,
            ws_pubsub_poll_timeout_seconds=0.01,
        ),
        redis_client=shared_redis,
    )

    table5_qr_token = create_qr_token(
        tenant_id=tenant.id,
        table_id=table5.id,
        table_number=5,
        qr_version=1,
        settings=order_settings,
    )
    chef_jwt = create_access_token(
        user_id=uuid4(),
        tenant_id=tenant.id,
        role=UserRole.CHEF,
        settings=order_settings,
    )
    waiter_jwt = create_access_token(
        user_id=uuid4(),
        tenant_id=tenant.id,
        role=UserRole.WAITER,
        settings=order_settings,
    )

    with TestClient(gw_app) as gw_client:
        with (
            gw_client.websocket_connect(f"/ws?token={chef_jwt}&channels=kds") as ws_chef,
            gw_client.websocket_connect(
                f"/ws?token={waiter_jwt}&channels=tables,kds"
            ) as ws_waiter,
        ):
            assert ws_chef.receive_json() == {
                "type": "connected",
                "tenant_id": str(tenant.id),
                "channels": ["kds"],
            }
            assert ws_waiter.receive_json() == {
                "type": "connected",
                "tenant_id": str(tenant.id),
                "channels": ["tables", "kds"],
            }

            assert gw_client.portal is not None

            async def _run_qr_flow() -> dict[str, Any]:
                async with AsyncClient(
                    transport=ASGITransport(app=order_app),
                    base_url="http://order",
                ) as api:
                    # 1. Zero-login customer reads Table 5 QR menu
                    menu_res = await api.get(f"/api/v1/qr/{table5_qr_token}/menu")
                    assert menu_res.status_code == 200, menu_res.text
                    menu_body = menu_res.json()
                    assert menu_body["tenant_name"] == "Bistro Istanbul"
                    assert menu_body["table_number"] == 5
                    by_name = {item["name"]: item for item in menu_body["items"]}
                    assert by_name["Adana Kebap"]["is_sold_out"] is False
                    assert by_name["Chef Special Lamb Shank"]["is_sold_out"] is True
                    for item in menu_body["items"]:
                        assert "stock_qty" not in item
                        assert "is_available" not in item

                    # 2. Sold-out item blocked with HTTP 400 without mutating Table 5
                    sold_out_res = await api.post(
                        f"/api/v1/qr/{table5_qr_token}/orders",
                        headers={"Idempotency-Key": str(uuid4())},
                        json={"items": [{"menu_item_id": str(sold_out.id), "quantity": 1}]},
                    )
                    assert sold_out_res.status_code == 400, sold_out_res.text
                    sold_out_body = sold_out_res.json()
                    assert sold_out_body["detail"] == "This item is currently sold out"
                    assert sold_out_body["menu_item_id"] == str(sold_out.id)
                    assert table5.status == TableStatus.EMPTY.value

                    # 3. Valid zero-login QR order creates pending ticket & turns Table 5 Yellow
                    idem_key = str(uuid4())
                    payload = {
                        "items": [
                            {
                                "menu_item_id": str(in_stock.id),
                                "quantity": 2,
                                "notes": "Az acılı",
                            }
                        ]
                    }
                    order_res = await api.post(
                        f"/api/v1/qr/{table5_qr_token}/orders",
                        headers={"Idempotency-Key": idem_key},
                        json=payload,
                    )
                    assert order_res.status_code == 201, order_res.text
                    order_body = order_res.json()
                    assert order_body["source"] == "qr"
                    assert order_body["table_number"] == 5
                    assert order_body["status"] == "pending"
                    assert order_body["message"] == "Your order has been sent to the kitchen"
                    assert table5.status == TableStatus.AWAITING_ORDER.value

                    # 4. Idempotent retry returns same order_id without duplicate event
                    retry_res = await api.post(
                        f"/api/v1/qr/{table5_qr_token}/orders",
                        headers={"Idempotency-Key": idem_key},
                        json=payload,
                    )
                    assert retry_res.status_code == 201, retry_res.text
                    assert retry_res.json()["order_id"] == order_body["order_id"]

                    await asyncio.sleep(0.05)
                    return dict(order_body)

            created = gw_client.portal.call(_run_qr_flow)
            order_id = created["order_id"]

            chef_events = _drain_events_until_pong(ws_chef)
            waiter_events = _drain_events_until_pong(ws_waiter)

            chef_new_orders = [ev for ev in chef_events if ev.get("event") == "new_order"]
            assert len(chef_new_orders) == 1
            assert chef_new_orders[0]["order_id"] == order_id
            assert chef_new_orders[0]["source"] == "qr"
            assert chef_new_orders[0]["table_number"] == 5
            assert chef_new_orders[0]["items"][0]["notes"] == "Az acılı"

            table_updates = [
                ev for ev in waiter_events if ev.get("event") == "table_status_changed"
            ]
            assert len(table_updates) == 1
            assert table_updates[0]["table_id"] == str(table5.id)
            assert table_updates[0]["table_number"] == 5
            assert table_updates[0]["status"] == "awaiting_order"

            # 5. Chef transitions preparing -> ready; QR status endpoint tracks both
            async def _run_kds_transitions() -> None:
                chef_headers = {"Authorization": f"Bearer {chef_jwt}"}
                async with AsyncClient(
                    transport=ASGITransport(app=order_app),
                    base_url="http://order",
                ) as api:
                    prep = await api.patch(
                        f"/api/v1/orders/{order_id}/preparing", headers=chef_headers
                    )
                    assert prep.status_code == 200, prep.text
                    qr_prep = await api.get(f"/api/v1/qr/{table5_qr_token}/orders/{order_id}")
                    assert qr_prep.status_code == 200
                    assert qr_prep.json()["status"] == "preparing"

                    ready = await api.patch(
                        f"/api/v1/orders/{order_id}/ready", headers=chef_headers
                    )
                    assert ready.status_code == 200, ready.text
                    qr_ready = await api.get(f"/api/v1/qr/{table5_qr_token}/orders/{order_id}")
                    assert qr_ready.status_code == 200
                    assert qr_ready.json()["status"] == "ready"
                    await asyncio.sleep(0.05)

            gw_client.portal.call(_run_kds_transitions)
            waiter_ready_events = _drain_events_until_pong(ws_waiter)
            ready_hits = [ev for ev in waiter_ready_events if ev.get("event") == "order_ready"]
            assert len(ready_hits) == 1
            assert ready_hits[0]["order_id"] == order_id
            assert ready_hits[0]["table_number"] == 5


def test_day18_scenario1_frontend_mobile_qr_kds_waiter_contracts() -> None:
    """Verify QR, KDS, and Waiter UI components satisfy Scenario 1 E2E contracts."""
    use_qr_src = (ROOT_DIR / "frontend" / "src" / "hooks" / "useQrOrdering.ts").read_text(
        encoding="utf-8"
    )
    qr_cart_src = (ROOT_DIR / "frontend" / "src" / "lib" / "qrCart.ts").read_text(
        encoding="utf-8"
    )
    qr_layout_src = (
        ROOT_DIR / "frontend" / "src" / "components" / "qr" / "QrMobileMenuLayout.tsx"
    ).read_text(encoding="utf-8")
    qr_drawer_src = (
        ROOT_DIR / "frontend" / "src" / "components" / "qr" / "QrCartDrawer.tsx"
    ).read_text(encoding="utf-8")
    qr_status_src = (
        ROOT_DIR / "frontend" / "src" / "components" / "qr" / "QrOrderStatusPanel.tsx"
    ).read_text(encoding="utf-8")
    kds_card_src = (
        ROOT_DIR / "frontend" / "src" / "components" / "kds" / "KdsTicketCard.tsx"
    ).read_text(encoding="utf-8")
    table_grid_src = (
        ROOT_DIR / "frontend" / "src" / "components" / "waiter" / "TablePlanGrid.tsx"
    ).read_text(encoding="utf-8")

    assert "err.status === 400" in use_qr_src
    assert "err.status === 409" in use_qr_src
    assert "sold out" in use_qr_src.lower()
    assert "Your order has been sent to the kitchen" in qr_cart_src
    assert "This item is currently sold out" in qr_cart_src
    assert 'data-sold-out={String(item.is_sold_out)}' in qr_layout_src
    assert 'aria-labelledby="qr-cart-drawer-title"' in qr_drawer_src
    assert "Confirm Order" in qr_drawer_src
    assert 'data-testid="qr-tracked-order"' in qr_status_src
    assert "data-order-source={order.source}" in kds_card_src
    assert "Mark Ready" in kds_card_src
    assert "data-table-number={table.table_number}" in table_grid_src
    assert "data-table-status={table.status}" in table_grid_src
    assert "awaiting_order" in table_grid_src
