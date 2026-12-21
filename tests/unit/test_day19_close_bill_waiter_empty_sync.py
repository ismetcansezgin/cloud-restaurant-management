"""Day 19 offline cross-service unit & contract tests: Close Bill -> Waiter Empty (Green).

Covers `@ismetcansezgin` Day 19 deliverable (`docs/IMPLEMENTATION_PLAN.md`):
- Scenario 2 Alt Flow A (`409 Conflict`): closing a table bill while an order is still
  `pending` returns `blocking_orders`, leaves table non-empty, and emits zero WS events.
- RBAC guard (`403 Forbidden`): Manager cannot close a bill and emits zero WS events.
- Scenario 2 Main Flow (`201 Created`): Cashier closing a bill emits
  `table_status_changed` (`status="empty"`) to ALL connected Tenant A Waiter tablets
  via `realtime-gateway`, with zero leak to Tenant B Waiters or Tenant A Chef (`kds`).
- Frontend Cashier -> Waiter static source contracts verifying `billingApi.closeBill`,
  `table_status_changed` handling, `cashier-bill-card`, `cashier-close-bill-button`,
  `cashier-unready-warning`, and `data-table-status`.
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
from tests.conftest import TEST_JWT_SECRET
from tests.unit.test_cashier_edge_cases_day19 import _FakeAsyncSession, _FakeStore
from tests.unit.test_realtime_gateway_day09 import FakePubSubRedis

from shared.models import (
    Order,
    OrderItem,
    OrderSource,
    OrderStatus,
    RestaurantTable,
    TableStatus,
    Tenant,
    UserRole,
)
from shared.security import create_access_token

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


def test_day19_close_bill_emits_empty_to_all_waiter_tablets_and_blocks_alt_flow_a() -> None:
    """Close Bill emits `table_status_changed` (empty) to both Tenant A Waiter WS clients."""
    now = datetime.now(UTC)
    tenant_a = Tenant(
        id=uuid4(),
        slug="bistro-istanbul",
        name="Bistro Istanbul",
        currency="TRY",
        tax_rate=Decimal("0.1000"),
        is_active=True,
    )
    tenant_b = Tenant(
        id=uuid4(),
        slug="aegean-kitchen",
        name="Aegean Kitchen",
        currency="TRY",
        tax_rate=Decimal("0.1000"),
        is_active=True,
    )
    table5 = RestaurantTable(
        id=uuid4(),
        tenant_id=tenant_a.id,
        table_number=5,
        name="Table 5",
        capacity=4,
        status=TableStatus.AWAITING_ORDER.value,
        qr_version=1,
        created_at=now,
        updated_at=now,
    )
    order = Order(
        id=uuid4(),
        tenant_id=tenant_a.id,
        table_id=table5.id,
        created_by_user_id=uuid4(),
        source=OrderSource.WAITER.value,
        status=OrderStatus.PENDING.value,
        subtotal=Decimal("260.00"),
        created_at=now,
        updated_at=now,
    )
    item = OrderItem(
        id=uuid4(),
        tenant_id=tenant_a.id,
        order_id=order.id,
        menu_item_id=uuid4(),
        item_name="Adana Kebap",
        quantity=1,
        unit_price=Decimal("260.00"),
        line_total=Decimal("260.00"),
        notes=None,
        created_at=now,
    )
    store = _FakeStore(
        tenants=[tenant_a, tenant_b],
        tables=[table5],
        orders=[order],
        order_items=[item],
    )
    shared_redis = FakePubSubRedis(healthy=True)

    billing_cfg_mod, billing_main_mod = _load_service("billing-reports-service")
    billing_settings = billing_cfg_mod.BillingReportsServiceSettings(
        jwt_secret_key=TEST_JWT_SECRET,
    )
    billing_app = billing_main_mod.create_app(
        billing_settings,
        redis_client=shared_redis,
        db_session_factory=lambda: _FakeAsyncSession(store),
    )

    gw_cfg_mod, gw_main_mod = _load_service("realtime-gateway")
    gw_app = gw_main_mod.create_app(
        gw_cfg_mod.RealtimeGatewaySettings(
            jwt_secret_key=TEST_JWT_SECRET,
            ws_pubsub_poll_timeout_seconds=0.01,
        ),
        redis_client=shared_redis,
    )

    cashier_jwt = create_access_token(
        user_id=uuid4(),
        tenant_id=tenant_a.id,
        role=UserRole.CASHIER,
        settings=billing_settings,
    )
    manager_jwt = create_access_token(
        user_id=uuid4(),
        tenant_id=tenant_a.id,
        role=UserRole.MANAGER,
        settings=billing_settings,
    )
    waiter_a1_jwt = create_access_token(
        user_id=uuid4(),
        tenant_id=tenant_a.id,
        role=UserRole.WAITER,
        settings=billing_settings,
    )
    waiter_a2_jwt = create_access_token(
        user_id=uuid4(),
        tenant_id=tenant_a.id,
        role=UserRole.WAITER,
        settings=billing_settings,
    )
    chef_a_jwt = create_access_token(
        user_id=uuid4(),
        tenant_id=tenant_a.id,
        role=UserRole.CHEF,
        settings=billing_settings,
    )
    waiter_b_jwt = create_access_token(
        user_id=uuid4(),
        tenant_id=tenant_b.id,
        role=UserRole.WAITER,
        settings=billing_settings,
    )

    with TestClient(gw_app) as gw_client:
        with (
            gw_client.websocket_connect(
                f"/ws?token={waiter_a1_jwt}&channels=tables,kds"
            ) as ws_waiter_a1,
            gw_client.websocket_connect(
                f"/ws?token={waiter_a2_jwt}&channels=tables,kds"
            ) as ws_waiter_a2,
            gw_client.websocket_connect(
                f"/ws?token={waiter_b_jwt}&channels=tables"
            ) as ws_waiter_b,
            gw_client.websocket_connect(f"/ws?token={chef_a_jwt}&channels=kds") as ws_chef_a,
        ):
            for ws in (ws_waiter_a1, ws_waiter_a2, ws_waiter_b, ws_chef_a):
                assert ws.receive_json()["type"] == "connected"

            assert gw_client.portal is not None

            async def _run_close_attempts() -> dict[str, Any]:
                async with AsyncClient(
                    transport=ASGITransport(app=billing_app),
                    base_url="http://billing",
                ) as api:
                    # Alt Flow A: pending order blocks close with 409 and emits no WS event
                    blocked_res = await api.post(
                        "/api/v1/bills/close",
                        headers={"Authorization": f"Bearer {cashier_jwt}"},
                        json={"table_id": str(table5.id), "payment_method": "card"},
                    )
                    assert blocked_res.status_code == 409, blocked_res.text
                    assert len(blocked_res.json()["blocking_orders"]) == 1
                    assert table5.status == TableStatus.AWAITING_ORDER.value

                    # Transition order to ready, confirm Manager still gets 403
                    order.status = OrderStatus.READY.value
                    denied_res = await api.post(
                        "/api/v1/bills/close",
                        headers={"Authorization": f"Bearer {manager_jwt}"},
                        json={"table_id": str(table5.id), "payment_method": "card"},
                    )
                    assert denied_res.status_code == 403, denied_res.text
                    assert table5.status == TableStatus.AWAITING_ORDER.value

                    await asyncio.sleep(0.04)
                    return {"blocked": True}

            gw_client.portal.call(_run_close_attempts)
            for ws in (ws_waiter_a1, ws_waiter_a2, ws_waiter_b, ws_chef_a):
                assert _drain_events_until_pong(ws) == []

            async def _run_valid_close() -> dict[str, Any]:
                async with AsyncClient(
                    transport=ASGITransport(app=billing_app),
                    base_url="http://billing",
                ) as api:
                    close_res = await api.post(
                        "/api/v1/bills/close",
                        headers={"Authorization": f"Bearer {cashier_jwt}"},
                        json={"table_id": str(table5.id), "payment_method": "card"},
                    )
                    assert close_res.status_code == 201, close_res.text
                    assert table5.status == TableStatus.EMPTY.value
                    assert order.status == OrderStatus.PAID.value
                    await asyncio.sleep(0.05)
                    return dict(close_res.json())

            receipt = gw_client.portal.call(_run_valid_close)
            assert receipt["payment_method"] == "card"
            assert receipt["table_number"] == 5

            for waiter_ws in (ws_waiter_a1, ws_waiter_a2):
                events = _drain_events_until_pong(waiter_ws)
                assert len(events) == 1
                ev = events[0]
                assert ev["event"] == "table_status_changed"
                assert ev["tenant_id"] == str(tenant_a.id)
                assert ev["table_id"] == str(table5.id)
                assert ev["table_number"] == 5
                assert ev["status"] == "empty"
                assert isinstance(ev.get("timestamp"), str) and ev["timestamp"]

            # Tenant B Waiter and Tenant A Chef must receive zero events
            assert _drain_events_until_pong(ws_waiter_b) == []
            assert _drain_events_until_pong(ws_chef_a) == []


def test_day19_frontend_cashier_to_waiter_empty_green_contracts() -> None:
    """Verify Cashier Close Bill and Waiter live Green/Empty UI source contracts."""
    use_cashier_src = (
        ROOT_DIR / "frontend" / "src" / "hooks" / "useCashierBilling.ts"
    ).read_text(encoding="utf-8")
    check_panel_src = (
        ROOT_DIR / "frontend" / "src" / "components" / "cashier" / "CashierCheckPanel.tsx"
    ).read_text(encoding="utf-8")
    bills_list_src = (
        ROOT_DIR / "frontend" / "src" / "components" / "cashier" / "CashierActiveBillsList.tsx"
    ).read_text(encoding="utf-8")
    use_waiter_src = (
        ROOT_DIR / "frontend" / "src" / "hooks" / "useWaiterFloorPlan.ts"
    ).read_text(encoding="utf-8")
    table_grid_src = (
        ROOT_DIR / "frontend" / "src" / "components" / "waiter" / "TablePlanGrid.tsx"
    ).read_text(encoding="utf-8")

    assert "billingApi.closeBill(" in use_cashier_src
    assert 'realtime.subscribe(\n      "table_status_changed"' in use_cashier_src
    assert 'data-testid="cashier-close-bill-button"' in check_panel_src
    assert 'data-testid="cashier-unready-warning"' in check_panel_src
    assert 'data-testid="cashier-bill-card"' in bills_list_src
    assert "data-can-close={String(isReady)}" in bills_list_src
    assert '"table_status_changed"' in use_waiter_src
    assert 'event.status === "empty"' in use_waiter_src
    assert "applyLiveTableStatusEvent" in use_waiter_src
    assert "data-table-status={table.status}" in table_grid_src
    assert "Green = Empty" in table_grid_src
