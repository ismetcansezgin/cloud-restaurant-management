"""Unit tests for Day 10 order-service KDS FIFO queue, transitions, and cancel."""

from __future__ import annotations

import importlib
import json
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis

from shared.audit import AuditAction
from shared.models import (
    MenuItem,
    Order,
    OrderItem,
    OrderSource,
    OrderStatus,
    RestaurantTable,
    StockLedger,
    TableStatus,
    UserRole,
)
from shared.redis_client import kds_channel, menu_cache_key, tables_channel
from shared.security import create_access_token

ROOT_DIR = Path(__file__).resolve().parents[2]
ORDER_SERVICE_DIR = ROOT_DIR / "services" / "order-service"


def _load_order_modules() -> tuple[ModuleType, ModuleType]:
    for name in [k for k in sys.modules if k == "app" or k.startswith("app.")]:
        sys.modules.pop(name, None)
    sys.path.insert(0, str(ORDER_SERVICE_DIR))
    try:
        config_mod = importlib.import_module("app.config")
        main_mod = importlib.import_module("app.main")
        return config_mod, main_mod
    finally:
        if sys.path and sys.path[0] == str(ORDER_SERVICE_DIR):
            sys.path.pop(0)


class _FakeScalarCollection:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)

    def first(self) -> Any | None:
        return self._rows[0] if self._rows else None


class _FakeResult:
    def __init__(
        self,
        *,
        rows: list[Any] | None = None,
        mappings: list[dict[str, Any]] | None = None,
    ) -> None:
        self._rows = rows or []
        self._mappings = mappings or []

    def scalars(self) -> _FakeScalarCollection:
        return _FakeScalarCollection(self._rows)

    def scalar_one_or_none(self) -> Any | None:
        return self._rows[0] if self._rows else None

    def all(self) -> list[Any]:
        return list(self._rows)

    def mappings(self) -> _FakeScalarCollection:
        return _FakeScalarCollection(self._mappings)


class _InMemoryKdsSession:
    """In-memory AsyncSession double supporting Day 10 KDS and cancel SQL/ORM operations."""

    def __init__(
        self,
        *,
        tables: list[RestaurantTable],
        menu_items: list[MenuItem],
        orders: list[Order],
    ) -> None:
        self.tables = {tbl.id: tbl for tbl in tables}
        self.menu_items = {item.id: item for item in menu_items}
        self.orders = {order.id: order for order in orders}
        self.stock_ledger: list[StockLedger] = []
        self.audit_logs: list[dict[str, Any]] = []
        self.restore_order: list[UUID] = []
        self._current_tenant_id: UUID | None = None

    async def __aenter__(self) -> _InMemoryKdsSession:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None

    @asynccontextmanager
    async def begin(self):
        yield

    def add(self, obj: Any) -> None:
        if isinstance(obj, StockLedger):
            self.stock_ledger.append(obj)

    async def flush(self) -> None:
        return None

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
        sql_text = str(statement)
        args = params or {}

        if "set_config('app.tenant_id'" in sql_text:
            self._current_tenant_id = UUID(str(args["tenant_id"]))
            return _FakeResult()

        if "INSERT INTO audit_logs" in sql_text:
            self.audit_logs.append(
                {
                    "id": args["id"],
                    "tenant_id": args["tenant_id"],
                    "user_id": args["user_id"],
                    "action": args["action"],
                    "entity_type": args["entity_type"],
                    "entity_id": args["entity_id"],
                    "metadata": json.loads(str(args["metadata"])),
                }
            )
            return _FakeResult()

        if "UPDATE menu_items" in sql_text and "stock_qty = stock_qty + :qty" in sql_text:
            item_id = UUID(str(args["item_id"]))
            tenant_id = UUID(str(args["tenant_id"]))
            qty = int(args["qty"])
            self.restore_order.append(item_id)
            item = self.menu_items.get(item_id)
            if item is None or item.tenant_id != tenant_id:
                return _FakeResult(mappings=[])
            item.stock_qty += qty
            item.updated_at = args["now"]
            return _FakeResult(
                mappings=[
                    {
                        "id": item.id,
                        "stock_qty": item.stock_qty,
                        "is_available": item.is_available,
                    }
                ]
            )

        if "FROM orders JOIN tables" in sql_text:
            active_statuses = {OrderStatus.PENDING.value, OrderStatus.PREPARING.value}
            matching = [
                (order, self.tables[order.table_id])
                for order in self.orders.values()
                if order.tenant_id == self._current_tenant_id and order.status in active_statuses
            ]
            matching.sort(key=lambda pair: (pair[0].created_at, pair[0].id))
            return _FakeResult(rows=matching)

        compiled = statement.compile()
        bound = list(compiled.params.values())

        if "FROM order_items" in sql_text:
            target_order_id = next(v for v in bound if isinstance(v, UUID))
            rows = [
                item
                for order in self.orders.values()
                if order.id == target_order_id and order.tenant_id == self._current_tenant_id
                for item in order.items
            ]
            return _FakeResult(rows=rows)

        if "orders.id !=" in sql_text and "SELECT orders.id" in sql_text:
            uuids = [v for v in bound if isinstance(v, UUID)]
            tenant_id, table_id, exclude_order_id = uuids[0], uuids[1], uuids[2]
            active_statuses = {OrderStatus.PENDING.value, OrderStatus.PREPARING.value}
            rows = [
                order.id
                for order in self.orders.values()
                if order.tenant_id == tenant_id
                and order.table_id == table_id
                and order.id != exclude_order_id
                and order.status in active_statuses
            ]
            return _FakeResult(rows=rows)

        if "orders.id !=" in sql_text and "SELECT orders.status" in sql_text:
            uuids = [v for v in bound if isinstance(v, UUID)]
            tenant_id, table_id, exclude_order_id = uuids[0], uuids[1], uuids[2]
            open_statuses = {
                OrderStatus.PENDING.value,
                OrderStatus.PREPARING.value,
                OrderStatus.READY.value,
                OrderStatus.DELIVERED.value,
            }
            rows = [
                order.status
                for order in self.orders.values()
                if order.tenant_id == tenant_id
                and order.table_id == table_id
                and order.id != exclude_order_id
                and order.status in open_statuses
            ]
            return _FakeResult(rows=rows)

        if "FROM orders" in sql_text:
            uuids = [v for v in bound if isinstance(v, UUID)]
            order_id, tenant_id = uuids[0], uuids[1]
            order = self.orders.get(order_id)
            if order is None or order.tenant_id != tenant_id:
                return _FakeResult(rows=[])
            return _FakeResult(rows=[order])

        if "SELECT tables.id, tables.table_number, tables.status" in sql_text:
            uuids = [v for v in bound if isinstance(v, UUID)]
            table_id, tenant_id = uuids[0], uuids[1]
            table = self.tables.get(table_id)
            if table is None or table.tenant_id != tenant_id:
                return _FakeResult(mappings=[])
            return _FakeResult(
                mappings=[
                    {
                        "id": table.id,
                        "table_number": table.table_number,
                        "status": table.status,
                    }
                ]
            )

        if "SELECT tables.status" in sql_text:
            uuids = [v for v in bound if isinstance(v, UUID)]
            table_id, tenant_id = uuids[0], uuids[1]
            table = self.tables.get(table_id)
            if table is None or table.tenant_id != tenant_id:
                return _FakeResult(rows=[])
            return _FakeResult(rows=[table.status])

        if "FROM tables" in sql_text:
            uuids = [v for v in bound if isinstance(v, UUID)]
            table_id, tenant_id = uuids[0], uuids[1]
            table = self.tables.get(table_id)
            if table is None or table.tenant_id != tenant_id:
                return _FakeResult(rows=[])
            return _FakeResult(rows=[table])

        raise AssertionError(f"Unhandled SQL in KDS unit test: {sql_text}")


def _build_fixture_data() -> tuple[
    UUID,
    UUID,
    RestaurantTable,
    MenuItem,
    MenuItem,
    list[Order],
]:
    now = datetime.now(UTC)
    tenant_a = uuid4()
    tenant_b = uuid4()

    table_a = RestaurantTable(
        id=uuid4(),
        tenant_id=tenant_a,
        table_number=5,
        name="Table 5",
        capacity=4,
        status=TableStatus.AWAITING_ORDER.value,
        qr_version=1,
        created_at=now,
        updated_at=now,
    )
    item_low = MenuItem(
        id=UUID("00000000-0000-4000-8000-000000000010"),
        tenant_id=tenant_a,
        name="Adana Kebap",
        category="Main Course",
        price=Decimal("180.00"),
        stock_qty=3,
        is_available=True,
        created_at=now,
        updated_at=now,
    )
    item_high = MenuItem(
        id=UUID("ffffffff-ffff-4fff-8fff-fffffffffff0"),
        tenant_id=tenant_a,
        name="Ayran",
        category="Drink",
        price=Decimal("30.00"),
        stock_qty=0,
        is_available=True,
        created_at=now,
        updated_at=now,
    )

    order_older = Order(
        id=uuid4(),
        tenant_id=tenant_a,
        table_id=table_a.id,
        source=OrderSource.QR.value,
        status=OrderStatus.PENDING.value,
        subtotal=Decimal("210.00"),
        created_at=now - timedelta(minutes=5),
        updated_at=now - timedelta(minutes=5),
    )
    order_older.items = [
        OrderItem(
            id=uuid4(),
            tenant_id=tenant_a,
            order_id=order_older.id,
            menu_item_id=item_high.id,
            item_name="Ayran",
            quantity=1,
            unit_price=Decimal("30.00"),
            line_total=Decimal("30.00"),
            notes=None,
            created_at=now - timedelta(minutes=5),
        ),
        OrderItem(
            id=uuid4(),
            tenant_id=tenant_a,
            order_id=order_older.id,
            menu_item_id=item_low.id,
            item_name="Adana Kebap",
            quantity=1,
            unit_price=Decimal("180.00"),
            line_total=Decimal("180.00"),
            notes="No onions",
            created_at=now - timedelta(minutes=4),
        ),
    ]

    order_newer = Order(
        id=uuid4(),
        tenant_id=tenant_a,
        table_id=table_a.id,
        source=OrderSource.WAITER.value,
        status=OrderStatus.PREPARING.value,
        subtotal=Decimal("180.00"),
        created_at=now - timedelta(minutes=1),
        updated_at=now - timedelta(minutes=1),
    )
    order_newer.items = [
        OrderItem(
            id=uuid4(),
            tenant_id=tenant_a,
            order_id=order_newer.id,
            menu_item_id=item_low.id,
            item_name="Adana Kebap",
            quantity=1,
            unit_price=Decimal("180.00"),
            line_total=Decimal("180.00"),
            notes=None,
            created_at=now - timedelta(minutes=1),
        )
    ]

    order_done = Order(
        id=uuid4(),
        tenant_id=tenant_a,
        table_id=table_a.id,
        source=OrderSource.WAITER.value,
        status=OrderStatus.READY.value,
        subtotal=Decimal("30.00"),
        created_at=now - timedelta(minutes=10),
        updated_at=now - timedelta(minutes=8),
    )
    order_done.items = []

    return tenant_a, tenant_b, table_a, item_low, item_high, [order_newer, order_older, order_done]


@pytest.mark.asyncio
async def test_kds_queue_fifo_and_rbac_enforcement() -> None:
    config_mod, main_mod = _load_order_modules()
    settings = config_mod.OrderServiceSettings(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    tenant_a, tenant_b, table_a, item_low, item_high, orders = _build_fixture_data()
    order_newer, order_older, _ = orders
    session = _InMemoryKdsSession(
        tables=[table_a],
        menu_items=[item_low, item_high],
        orders=orders,
    )
    app = main_mod.create_app(
        settings,
        redis_client=InMemoryRedis(),
        db_session_factory=lambda: session,
    )

    chef_tok = create_access_token(
        user_id=uuid4(),
        tenant_id=tenant_a,
        role=UserRole.CHEF,
        settings=settings,
    )
    waiter_tok = create_access_token(
        user_id=uuid4(),
        tenant_id=tenant_a,
        role=UserRole.WAITER,
        settings=settings,
    )
    other_chef_tok = create_access_token(
        user_id=uuid4(),
        tenant_id=tenant_b,
        role=UserRole.CHEF,
        settings=settings,
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        res_forbidden = await client.get(
            "/api/v1/orders/kds",
            headers={"Authorization": f"Bearer {waiter_tok}"},
        )
        assert res_forbidden.status_code == 403

        res_kds = await client.get(
            "/api/v1/orders/kds",
            headers={"Authorization": f"Bearer {chef_tok}"},
        )
        assert res_kds.status_code == 200
        body = res_kds.json()
        # Only pending/preparing orders returned strictly FIFO (older first, ready excluded).
        assert [o["order_id"] for o in body["orders"]] == [
            str(order_older.id),
            str(order_newer.id),
        ]
        assert body["orders"][0]["source"] == "qr"
        assert body["orders"][0]["status"] == "pending"
        assert body["orders"][1]["status"] == "preparing"

        # Tenant B chef sees empty KDS queue.
        res_other = await client.get(
            "/api/v1/orders/kds",
            headers={"Authorization": f"Bearer {other_chef_tok}"},
        )
        assert res_other.status_code == 200
        assert res_other.json() == {"orders": []}


@pytest.mark.asyncio
async def test_kds_preparing_ready_delivered_transitions_table_and_events() -> None:
    config_mod, main_mod = _load_order_modules()
    settings = config_mod.OrderServiceSettings(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    tenant_a, tenant_b, table_a, item_low, item_high, orders = _build_fixture_data()
    order_newer, order_older, _ = orders
    # Keep only the two active orders on table_a so second ready moves table -> occupied.
    session = _InMemoryKdsSession(
        tables=[table_a],
        menu_items=[item_low, item_high],
        orders=[order_older, order_newer],
    )
    fake_redis = InMemoryRedis()
    app = main_mod.create_app(
        settings,
        redis_client=fake_redis,
        db_session_factory=lambda: session,
    )

    chef_tok = create_access_token(
        user_id=uuid4(),
        tenant_id=tenant_a,
        role=UserRole.CHEF,
        settings=settings,
    )
    waiter_tok = create_access_token(
        user_id=uuid4(),
        tenant_id=tenant_a,
        role=UserRole.WAITER,
        settings=settings,
    )
    cashier_tok = create_access_token(
        user_id=uuid4(),
        tenant_id=tenant_a,
        role=UserRole.CASHIER,
        settings=settings,
    )
    tenant_b_chef = create_access_token(
        user_id=uuid4(),
        tenant_id=tenant_b,
        role=UserRole.CHEF,
        settings=settings,
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Cross-tenant order access returns 404.
        assert (
            await client.patch(
                f"/api/v1/orders/{order_older.id}/ready",
                headers={"Authorization": f"Bearer {tenant_b_chef}"},
            )
        ).status_code == 404

        # Waiter cannot mark preparing or ready.
        assert (
            await client.patch(
                f"/api/v1/orders/{order_older.id}/preparing",
                headers={"Authorization": f"Bearer {waiter_tok}"},
            )
        ).status_code == 403
        assert (
            await client.patch(
                f"/api/v1/orders/{order_older.id}/ready",
                headers={"Authorization": f"Bearer {waiter_tok}"},
            )
        ).status_code == 403

        # pending -> preparing
        prep_res = await client.patch(
            f"/api/v1/orders/{order_older.id}/preparing",
            headers={"Authorization": f"Bearer {chef_tok}"},
        )
        assert prep_res.status_code == 200
        assert prep_res.json()["status"] == "preparing"
        assert prep_res.json()["table_status"] == "awaiting_order"
        assert len(fake_redis.published) == 1
        assert json.loads(fake_redis.published[0][1])["event"] == "order_preparing"

        # Invalid duplicate preparing transition -> 409
        assert (
            await client.patch(
                f"/api/v1/orders/{order_older.id}/preparing",
                headers={"Authorization": f"Bearer {chef_tok}"},
            )
        ).status_code == 409

        # First ready: order_newer is still preparing, so table stays awaiting_order.
        ready_one = await client.patch(
            f"/api/v1/orders/{order_older.id}/ready",
            headers={"Authorization": f"Bearer {chef_tok}"},
        )
        assert ready_one.status_code == 200
        assert ready_one.json()["status"] == "ready"
        assert ready_one.json()["table_status"] == "awaiting_order"
        assert len(fake_redis.published) == 2
        assert json.loads(fake_redis.published[1][1])["event"] == "order_ready"

        # Second ready: no remaining pending/preparing orders -> table turns occupied.
        ready_two = await client.patch(
            f"/api/v1/orders/{order_newer.id}/ready",
            headers={"Authorization": f"Bearer {chef_tok}"},
        )
        assert ready_two.status_code == 200
        assert ready_two.json()["table_status"] == "occupied"
        assert table_a.status == TableStatus.OCCUPIED.value
        assert len(fake_redis.published) == 4
        ev_ready = json.loads(fake_redis.published[2][1])
        ev_table = json.loads(fake_redis.published[3][1])
        assert fake_redis.published[2][0] == kds_channel(tenant_a)
        assert ev_ready["event"] == "order_ready"
        assert fake_redis.published[3][0] == tables_channel(tenant_a)
        assert ev_table["event"] == "table_status_changed"
        assert ev_table["status"] == "occupied"

        # Duplicate ready -> 409
        assert (
            await client.patch(
                f"/api/v1/orders/{order_older.id}/ready",
                headers={"Authorization": f"Bearer {chef_tok}"},
            )
        ).status_code == 409

        # Cashier cannot mark delivered; Waiter can mark ready -> delivered.
        assert (
            await client.patch(
                f"/api/v1/orders/{order_older.id}/delivered",
                headers={"Authorization": f"Bearer {cashier_tok}"},
            )
        ).status_code == 403
        deliv_res = await client.patch(
            f"/api/v1/orders/{order_older.id}/delivered",
            headers={"Authorization": f"Bearer {waiter_tok}"},
        )
        assert deliv_res.status_code == 200
        assert deliv_res.json()["status"] == "delivered"

        # Duplicate delivered -> 409
        assert (
            await client.patch(
                f"/api/v1/orders/{order_older.id}/delivered",
                headers={"Authorization": f"Bearer {waiter_tok}"},
            )
        ).status_code == 409

    actions = [entry["action"] for entry in session.audit_logs]
    assert actions == [
        AuditAction.ORDER_READY.value,
        AuditAction.ORDER_READY.value,
        AuditAction.ORDER_DELIVERED.value,
    ]


@pytest.mark.asyncio
async def test_cancel_order_restores_stock_recalculates_table_and_emits_events() -> None:
    config_mod, main_mod = _load_order_modules()
    settings = config_mod.OrderServiceSettings(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    tenant_a, _, table_a, item_low, item_high, orders = _build_fixture_data()
    order_newer, order_older, order_done = orders
    # Start with only `order_older` (pending) -> cancelling leaves table empty.
    session = _InMemoryKdsSession(
        tables=[table_a],
        menu_items=[item_low, item_high],
        orders=[order_older],
    )
    fake_redis = InMemoryRedis()
    await fake_redis.set(menu_cache_key(tenant_a), "stale", ex=300)
    app = main_mod.create_app(
        settings,
        redis_client=fake_redis,
        db_session_factory=lambda: session,
    )

    waiter_tok = create_access_token(
        user_id=uuid4(),
        tenant_id=tenant_a,
        role=UserRole.WAITER,
        settings=settings,
    )
    chef_tok = create_access_token(
        user_id=uuid4(),
        tenant_id=tenant_a,
        role=UserRole.CHEF,
        settings=settings,
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Chef cannot cancel orders (waiter/manager only).
        assert (
            await client.patch(
                f"/api/v1/orders/{order_older.id}/cancel",
                headers={"Authorization": f"Bearer {chef_tok}"},
                json={"reason": "Customer changed mind"},
            )
        ).status_code == 403

        # Blank reason rejected with 422.
        assert (
            await client.patch(
                f"/api/v1/orders/{order_older.id}/cancel",
                headers={"Authorization": f"Bearer {waiter_tok}"},
                json={"reason": "   "},
            )
        ).status_code == 422

        cancel_res = await client.patch(
            f"/api/v1/orders/{order_older.id}/cancel",
            headers={"Authorization": f"Bearer {waiter_tok}"},
            json={"reason": "Customer changed mind"},
        )
        assert cancel_res.status_code == 200
        assert cancel_res.json()["status"] == "cancelled"
        assert cancel_res.json()["table_status"] == "empty"

        # Second cancel -> 409 Conflict.
        assert (
            await client.patch(
                f"/api/v1/orders/{order_older.id}/cancel",
                headers={"Authorization": f"Bearer {waiter_tok}"},
                json={"reason": "Duplicate cancel"},
            )
        ).status_code == 409

    # Deterministic ascending stock restore order + exact quantities restored.
    assert session.restore_order == [item_low.id, item_high.id]
    assert item_low.stock_qty == 4
    assert item_high.stock_qty == 1
    assert order_older.cancel_reason == "Customer changed mind"
    assert table_a.status == TableStatus.EMPTY.value
    assert await fake_redis.get(menu_cache_key(tenant_a)) is None
    assert [entry.delta_qty for entry in session.stock_ledger] == [1, 1]

    assert len(session.audit_logs) == 1
    assert session.audit_logs[0]["action"] == AuditAction.ORDER_CANCELLED.value
    assert session.audit_logs[0]["metadata"]["reason"] == "Customer changed mind"

    events = [(ch, json.loads(raw)) for ch, raw in fake_redis.published]
    assert [ev["event"] for _, ev in events] == [
        "order_cancelled",
        "stock_updated",
        "stock_updated",
        "table_status_changed",
    ]
    assert events[0][0] == kds_channel(tenant_a)
    assert events[0][1]["reason"] == "Customer changed mind"
    assert events[1][1]["menu_item_id"] == str(item_low.id)
    assert events[1][1]["stock_qty"] == 4
    assert events[2][1]["menu_item_id"] == str(item_high.id)
    assert events[2][1]["is_sold_out"] is False
    assert events[3][1]["status"] == "empty"

    # Verify table recalculation branches: remaining ready order -> occupied;
    # remaining preparing order -> awaiting_order.
    session_occ = _InMemoryKdsSession(
        tables=[table_a],
        menu_items=[item_low, item_high],
        orders=[order_newer, order_done],
    )
    table_a.status = TableStatus.AWAITING_ORDER.value
    app_occ = main_mod.create_app(
        settings,
        redis_client=InMemoryRedis(),
        db_session_factory=lambda: session_occ,
    )
    async with AsyncClient(transport=ASGITransport(app=app_occ), base_url="http://test") as client:
        res_occ = await client.patch(
            f"/api/v1/orders/{order_newer.id}/cancel",
            headers={"Authorization": f"Bearer {waiter_tok}"},
            json={"reason": "Kitchen delay"},
        )
        assert res_occ.status_code == 200
        assert res_occ.json()["table_status"] == "occupied"

        # Cancelling an already-ready order returns 409 Conflict.
        res_ready_cancel = await client.patch(
            f"/api/v1/orders/{order_done.id}/cancel",
            headers={"Authorization": f"Bearer {waiter_tok}"},
            json={"reason": "Too late"},
        )
        assert res_ready_cancel.status_code == 409
