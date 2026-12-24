"""Day 20 offline cross-service unit & contract tests: stock-worker -> Manager live stock UI.

Covers `@ismetcansezgin` Day 20 deliverable (`docs/IMPLEMENTATION_PLAN.md`):
- Order placement (`order-service`) reserves stock atomically and pushes a job onto
  `queue:stock_deduction`.
- `StockWorker.execute_job` (`services/stock-worker/worker.py`) writes an idempotent
  `stock_ledger` row, invalidates the tenant menu cache, and publishes `stock_updated`
  onto `tenant:{tid}:tables`.
- `realtime-gateway` delivers `stock_updated` to **Tenant A Manager** (`tables,kds`)
  while strictly isolating **Tenant B Manager** and **Tenant A Chef** (`kds`).
- Partial deduction (`5 -> 2`, `is_sold_out=False`), final-unit sellout (`2 -> 0`,
  `is_sold_out=True`), and idempotent redelivery (`inserted_rows == 0`).
- Static frontend contracts confirming `/manager` subscribes to `stock_updated`, applies
  updates immutably via `applyStockUpdateToMenu`, and renders `Low Stock` / `Sold Out`.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET
from tests.unit.test_order_day11_qr import _InMemoryQrSession
from tests.unit.test_realtime_gateway_day09 import FakePubSubRedis
from tests.unit.test_stock_worker_day10 import _load_worker_module

from shared.models import (
    MenuItem,
    RestaurantTable,
    TableStatus,
    Tenant,
    UserRole,
)
from shared.redis_client import STOCK_DEDUCTION_QUEUE, menu_cache_key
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


class _WorkerMappingResult:
    def __init__(self, row: dict[str, Any] | None) -> None:
        self._row = row

    def mappings(self) -> _WorkerMappingResult:
        return self

    def first(self) -> dict[str, Any] | None:
        return self._row


class _WorkerRowResult:
    def __init__(self, row: tuple[Any, ...] | None) -> None:
        self._row = row

    def first(self) -> tuple[Any, ...] | None:
        return self._row


class _WorkerMenuSession:
    """AsyncSession double sharing MenuItem state with `_InMemoryQrSession` for StockWorker."""

    def __init__(
        self,
        *,
        items_by_id: dict[UUID, MenuItem],
        ledger_keys: set[tuple[UUID, UUID]],
    ) -> None:
        self._items_by_id = items_by_id
        self._ledger_keys = ledger_keys
        self._bound_tenant: str | None = None

    @asynccontextmanager
    async def begin(self) -> Any:
        yield self

    async def __aenter__(self) -> _WorkerMenuSession:
        return self

    async def __aexit__(self, *args: Any) -> None:
        del args
        return None

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
        sql_text = str(statement)
        args = params or {}
        if "set_config('app.tenant_id'" in sql_text:
            self._bound_tenant = str(args["tenant_id"])
            return _WorkerRowResult(None)
        if "INSERT INTO stock_ledger" in sql_text:
            key = (UUID(str(args["job_id"])), UUID(str(args["menu_item_id"])))
            if key in self._ledger_keys:
                return _WorkerRowResult(None)
            self._ledger_keys.add(key)
            return _WorkerRowResult((args["id"],))
        if "FROM menu_items" in sql_text:
            item_id = UUID(str(args["menu_item_id"]))
            item = self._items_by_id.get(item_id)
            if item is None or str(item.tenant_id) != self._bound_tenant:
                return _WorkerMappingResult(None)
            return _WorkerMappingResult(
                {"stock_qty": item.stock_qty, "is_available": item.is_available}
            )
        raise AssertionError(f"Unexpected SQL statement in worker session: {sql_text}")


def test_day20_manager_ws_receives_stock_worker_deductions_and_sellout_isolated() -> None:
    """Manager WS receives live `stock_updated` from StockWorker (5 -> 2 -> 0) with isolation."""
    now = datetime.now(UTC)
    tenant_a = Tenant(
        id=uuid4(),
        slug="bistro-istanbul",
        name="Bistro Istanbul",
        currency="TRY",
        is_active=True,
    )
    tenant_b = Tenant(
        id=uuid4(),
        slug="aegean-kitchen",
        name="Aegean Kitchen",
        currency="TRY",
        is_active=True,
    )
    table = RestaurantTable(
        id=uuid4(),
        tenant_id=tenant_a.id,
        table_number=3,
        name="Table 3",
        capacity=4,
        status=TableStatus.EMPTY.value,
        qr_version=1,
        created_at=now,
        updated_at=now,
    )
    item = MenuItem(
        id=uuid4(),
        tenant_id=tenant_a.id,
        name="Kuzu Pirzola",
        category="Main Course",
        description="Chargrilled lamb chops",
        price=Decimal("320.00"),
        stock_qty=5,
        is_available=True,
        created_at=now,
        updated_at=now,
    )

    order_session = _InMemoryQrSession(
        tenants=[tenant_a, tenant_b],
        tables=[table],
        menu_items=[item],
    )
    ledger_keys: set[tuple[UUID, UUID]] = set()
    items_by_id = {item.id: item}

    def _worker_session_factory() -> _WorkerMenuSession:
        return _WorkerMenuSession(items_by_id=items_by_id, ledger_keys=ledger_keys)

    shared_redis = FakePubSubRedis(healthy=True)
    worker_mod = _load_worker_module()
    worker = worker_mod.StockWorker(
        session_factory=_worker_session_factory,
        redis_client=shared_redis,
    )

    order_cfg_mod, order_main_mod = _load_service("order-service")
    order_settings = order_cfg_mod.OrderServiceSettings(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    order_app = order_main_mod.create_app(
        order_settings,
        redis_client=shared_redis,
        db_session_factory=lambda: order_session,
    )

    gw_cfg_mod, gw_main_mod = _load_service("realtime-gateway")
    gw_app = gw_main_mod.create_app(
        gw_cfg_mod.RealtimeGatewaySettings(
            jwt_secret_key=TEST_JWT_SECRET,
            ws_pubsub_poll_timeout_seconds=0.01,
        ),
        redis_client=shared_redis,
    )

    waiter_a_jwt = create_access_token(
        user_id=uuid4(),
        tenant_id=tenant_a.id,
        role=UserRole.WAITER,
        settings=order_settings,
    )
    manager_a_jwt = create_access_token(
        user_id=uuid4(),
        tenant_id=tenant_a.id,
        role=UserRole.MANAGER,
        settings=order_settings,
    )
    manager_b_jwt = create_access_token(
        user_id=uuid4(),
        tenant_id=tenant_b.id,
        role=UserRole.MANAGER,
        settings=order_settings,
    )
    chef_a_jwt = create_access_token(
        user_id=uuid4(),
        tenant_id=tenant_a.id,
        role=UserRole.CHEF,
        settings=order_settings,
    )
    qr_token = create_qr_token(
        tenant_id=tenant_a.id,
        table_id=table.id,
        table_number=3,
        qr_version=1,
        settings=order_settings,
    )

    with TestClient(gw_app) as gw_client:
        with (
            gw_client.websocket_connect(
                f"/ws?token={manager_a_jwt}&channels=tables,kds"
            ) as ws_mgr_a,
            gw_client.websocket_connect(
                f"/ws?token={manager_b_jwt}&channels=tables,kds"
            ) as ws_mgr_b,
            gw_client.websocket_connect(f"/ws?token={chef_a_jwt}&channels=kds") as ws_chef_a,
        ):
            for ws in (ws_mgr_a, ws_mgr_b, ws_chef_a):
                assert ws.receive_json()["type"] == "connected"

            assert gw_client.portal is not None

            async def _step_partial_deduction() -> None:
                await shared_redis.set(menu_cache_key(tenant_a.id), "cached-menu")
                async with AsyncClient(
                    transport=ASGITransport(app=order_app), base_url="http://order"
                ) as api:
                    res = await api.post(
                        "/api/v1/orders",
                        headers={
                            "Authorization": f"Bearer {waiter_a_jwt}",
                            "Idempotency-Key": str(uuid4()),
                        },
                        json={
                            "table_id": str(table.id),
                            "items": [{"menu_item_id": str(item.id), "quantity": 3}],
                        },
                    )
                    assert res.status_code == 201, res.text
                    assert item.stock_qty == 2

                popped = await shared_redis.brpop([STOCK_DEDUCTION_QUEUE], timeout=1)
                assert popped is not None
                job = worker_mod.StockDeductionJob.model_validate(json.loads(popped[1]))
                result = await worker.execute_job(job)
                assert result.inserted_rows == 1
                assert result.published_events == 1
                assert await shared_redis.get(menu_cache_key(tenant_a.id)) is None
                await asyncio.sleep(0.05)

            gw_client.portal.call(_step_partial_deduction)
            mgr_a_events = _drain_events_until_pong(ws_mgr_a)
            stock_events = [ev for ev in mgr_a_events if ev.get("event") == "stock_updated"]
            assert len(stock_events) == 1
            assert stock_events[0]["tenant_id"] == str(tenant_a.id)
            assert stock_events[0]["menu_item_id"] == str(item.id)
            assert stock_events[0]["stock_qty"] == 2
            assert stock_events[0]["is_sold_out"] is False
            assert isinstance(stock_events[0].get("timestamp"), str)

            assert _drain_events_until_pong(ws_mgr_b) == []
            chef_events = _drain_events_until_pong(ws_chef_a)
            assert all(ev.get("event") != "stock_updated" for ev in chef_events)

            async def _step_sellout_and_redelivery() -> None:
                async with AsyncClient(
                    transport=ASGITransport(app=order_app), base_url="http://order"
                ) as api:
                    res = await api.post(
                        f"/api/v1/qr/{qr_token}/orders",
                        headers={"Idempotency-Key": str(uuid4())},
                        json={"items": [{"menu_item_id": str(item.id), "quantity": 2}]},
                    )
                    assert res.status_code == 201, res.text
                    assert item.stock_qty == 0

                popped = await shared_redis.brpop([STOCK_DEDUCTION_QUEUE], timeout=1)
                assert popped is not None
                job = worker_mod.StockDeductionJob.model_validate(json.loads(popped[1]))
                first_run = await worker.execute_job(job)
                assert first_run.inserted_rows == 1
                assert first_run.published_events == 1

                # Idempotent redelivery of the exact same job must not duplicate stock_ledger
                replay_run = await worker.execute_job(job)
                assert replay_run.inserted_rows == 0
                await asyncio.sleep(0.05)

            gw_client.portal.call(_step_sellout_and_redelivery)
            mgr_a_sellout = _drain_events_until_pong(ws_mgr_a)
            sellout_events = [ev for ev in mgr_a_sellout if ev.get("event") == "stock_updated"]
            assert sellout_events[-1]["menu_item_id"] == str(item.id)
            assert sellout_events[-1]["stock_qty"] == 0
            assert sellout_events[-1]["is_sold_out"] is True
            assert len(ledger_keys) == 2

            assert _drain_events_until_pong(ws_mgr_b) == []
            chef_sellout = _drain_events_until_pong(ws_chef_a)
            assert all(ev.get("event") != "stock_updated" for ev in chef_sellout)


def test_day20_manager_frontend_live_stock_update_contracts() -> None:
    """Verify `/manager` UI wires `stock_updated` WS events to live stock & sold-out badges."""
    use_mgr_src = (
        ROOT_DIR / "frontend" / "src" / "hooks" / "useManagerDashboard.ts"
    ).read_text(encoding="utf-8")
    mgr_lib_src = (
        ROOT_DIR / "frontend" / "src" / "lib" / "managerDashboard.ts"
    ).read_text(encoding="utf-8")
    menu_tab_src = (
        ROOT_DIR / "frontend" / "src" / "components" / "manager" / "ManagerMenuStockTab.tsx"
    ).read_text(encoding="utf-8")
    ws_client_src = (ROOT_DIR / "frontend" / "src" / "lib" / "wsClient.ts").read_text(
        encoding="utf-8"
    )

    assert 'manager: ["tables", "kds"]' in ws_client_src
    assert '"stock_updated"' in use_mgr_src
    assert "applyStockUpdateToMenu" in use_mgr_src
    assert "export function applyStockUpdateToMenu" in mgr_lib_src
    assert "data-menu-item-id={item.id}" in menu_tab_src
    assert "data-stock-qty={item.stock_qty}" in menu_tab_src
    assert "Low Stock" in menu_tab_src
    assert "Sold Out" in menu_tab_src
