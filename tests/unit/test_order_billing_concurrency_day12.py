"""Unit tests for Day 12 canonical lock ordering (`tables -> orders -> menu_items`)."""

from __future__ import annotations

import importlib
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis

from shared.models import (
    IdempotencyKey,
    MenuItem,
    Order,
    OrderItem,
    OrderSource,
    OrderStatus,
    RestaurantTable,
    StockLedger,
    TableStatus,
    Tenant,
    UserRole,
)
from shared.security import create_access_token, create_qr_token

ROOT_DIR = Path(__file__).resolve().parents[2]
ORDER_SERVICE_DIR = ROOT_DIR / "services" / "order-service"


def _load_order_modules() -> tuple[Any, Any]:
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


class _SpyRedis(InMemoryRedis):
    def __init__(self, trace: list[str]) -> None:
        super().__init__()
        self._trace = trace

    async def publish(self, channel: str, message: str) -> int:
        self._trace.append(f"redis:publish:{channel}")
        return await super().publish(channel, message)

    async def lpush(self, key: str, *values: str) -> int:
        self._trace.append(f"redis:lpush:{key}")
        return await super().lpush(key, *values)

    async def delete(self, *keys: str) -> int:
        self._trace.append(f"redis:delete:{','.join(keys)}")
        return await super().delete(*keys)


class _FakeScalars:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)

    def first(self) -> Any | None:
        return self._rows[0] if self._rows else None


class _FakeMappings:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def first(self) -> dict[str, Any] | None:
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

    def scalar_one_or_none(self) -> Any | None:
        return self._rows[0] if self._rows else None

    def scalars(self) -> _FakeScalars:
        return _FakeScalars(self._rows)

    def mappings(self) -> _FakeMappings:
        return _FakeMappings(self._mappings)


class _TracingOrderSession:
    """AsyncSession double recording lock order, stock updates, and commits."""

    def __init__(
        self,
        *,
        tenants: list[Tenant],
        tables: list[RestaurantTable],
        menu_items: list[MenuItem],
        orders: list[Order] | None = None,
        order_items: list[OrderItem] | None = None,
        trace: list[str],
    ) -> None:
        self.tenants = {t.id: t for t in tenants}
        self.tables = {tbl.id: tbl for tbl in tables}
        self.menu_items = {item.id: item for item in menu_items}
        self.orders = {o.id: o for o in (orders or [])}
        self.order_items = list(order_items or [])
        self.idempotency_keys: list[IdempotencyKey] = []
        self.stock_ledger: list[StockLedger] = []
        self.trace = trace
        self.bound_tenant_id: UUID | None = None

    async def __aenter__(self) -> _TracingOrderSession:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None

    @asynccontextmanager
    async def begin(self) -> Any:
        yield

    def add(self, obj: Any) -> None:
        if isinstance(obj, Order):
            self.orders[obj.id] = obj
        elif isinstance(obj, IdempotencyKey):
            self.idempotency_keys.append(obj)
        elif isinstance(obj, StockLedger):
            self.stock_ledger.append(obj)

    def add_all(self, objs: list[Any]) -> None:
        for obj in objs:
            if isinstance(obj, OrderItem):
                self.order_items.append(obj)

    async def delete(self, obj: Any) -> None:
        if isinstance(obj, IdempotencyKey) and obj in self.idempotency_keys:
            self.idempotency_keys.remove(obj)

    async def flush(self) -> None:
        self.trace.append("flush")

    async def commit(self) -> None:
        self.trace.append("commit")

    def _extract_criteria(self, statement: Any) -> dict[str, Any]:
        values: dict[str, Any] = {}
        for criterion in getattr(statement, "_where_criteria", ()):
            left = getattr(criterion, "left", None)
            right = getattr(criterion, "right", None)
            col_name = getattr(left, "name", None)
            if col_name is not None:
                if hasattr(right, "value"):
                    values[col_name] = right.value
                elif type(right).__name__ == "True_":
                    values[col_name] = True
                elif type(right).__name__ == "False_":
                    values[col_name] = False
        return values

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
        sql_text = str(statement)
        args = params or {}
        is_for_update = "FOR UPDATE" in sql_text.upper()

        if "set_config('app.tenant_id'" in sql_text:
            self.bound_tenant_id = UUID(str(args["tenant_id"]))
            return _FakeResult()

        if "pg_advisory_xact_lock" in sql_text:
            return _FakeResult()

        if "INSERT INTO audit_logs" in sql_text:
            return _FakeResult()

        if "UPDATE menu_items" in sql_text and "stock_qty = stock_qty - :qty" in sql_text:
            self.trace.append("reserve:menu_items")
            item = self.menu_items.get(UUID(str(args["item_id"])))
            qty = int(args["qty"])
            if item is None or item.tenant_id != self.bound_tenant_id or item.stock_qty < qty:
                return _FakeResult(mappings=[])
            item.stock_qty -= qty
            return _FakeResult(
                mappings=[
                    {
                        "id": item.id,
                        "name": item.name,
                        "price": item.price,
                        "stock_qty": item.stock_qty,
                    }
                ]
            )

        if "UPDATE menu_items" in sql_text and "stock_qty = stock_qty + :qty" in sql_text:
            self.trace.append("restore:menu_items")
            item = self.menu_items.get(UUID(str(args["item_id"])))
            qty = int(args["qty"])
            if item is None or item.tenant_id != self.bound_tenant_id:
                return _FakeResult(mappings=[])
            item.stock_qty += qty
            return _FakeResult(
                mappings=[
                    {
                        "id": item.id,
                        "stock_qty": item.stock_qty,
                        "is_available": item.is_available,
                    }
                ]
            )

        column_descriptions = getattr(statement, "column_descriptions", None)
        first_desc = column_descriptions[0] if column_descriptions else {}
        entity = first_desc.get("entity")
        expr = first_desc.get("expr")

        if entity is Tenant:
            criteria = self._extract_criteria(statement)
            matched = [
                t
                for t in self.tenants.values()
                if ("id" not in criteria or t.id == criteria["id"])
                and ("is_active" not in criteria or t.is_active is criteria["is_active"])
            ]
            if getattr(expr, "name", None) == "currency":
                return _FakeResult(rows=[t.currency for t in matched])
            return _FakeResult(rows=matched)

        if entity is IdempotencyKey:
            criteria = self._extract_criteria(statement)
            return _FakeResult(
                rows=[
                    row
                    for row in self.idempotency_keys
                    if row.tenant_id == self.bound_tenant_id
                    and ("key" not in criteria or row.key == criteria["key"])
                ]
            )

        if entity is RestaurantTable:
            criteria = self._extract_criteria(statement)
            if is_for_update:
                self.trace.append("lock:tables")
            matched_tables = [
                tbl
                for tbl in self.tables.values()
                if tbl.tenant_id == self.bound_tenant_id
                and ("id" not in criteria or tbl.id == criteria["id"])
            ]
            return _FakeResult(rows=matched_tables)

        if entity is OrderItem:
            criteria = self._extract_criteria(statement)
            return _FakeResult(
                rows=[
                    oi
                    for oi in self.order_items
                    if oi.tenant_id == self.bound_tenant_id
                    and ("order_id" not in criteria or oi.order_id == criteria["order_id"])
                ]
            )

        if entity is Order:
            if is_for_update:
                self.trace.append("lock:orders")
            if "orders.id !=" in sql_text and "SELECT orders.id" in sql_text:
                return _FakeResult(rows=[])
            if "orders.id !=" in sql_text and "SELECT orders.status" in sql_text:
                return _FakeResult(rows=[])
            criteria = self._extract_criteria(statement)
            return _FakeResult(
                rows=[
                    o
                    for o in self.orders.values()
                    if o.tenant_id == self.bound_tenant_id
                    and ("id" not in criteria or o.id == criteria["id"])
                ]
            )

        if entity is MenuItem:
            criteria = self._extract_criteria(statement)
            matched_items = [
                item
                for item in self.menu_items.values()
                if item.tenant_id == self.bound_tenant_id
                and ("id" not in criteria or item.id == criteria["id"])
            ]
            if getattr(expr, "name", None) == "id":
                return _FakeResult(rows=[i.id for i in matched_items])
            return _FakeResult(rows=matched_items)

        raise AssertionError(f"Unhandled statement: {sql_text}")


@pytest.mark.asyncio
async def test_kds_transitions_and_cancel_lock_table_then_order_and_commit() -> None:
    config_mod, main_mod = _load_order_modules()
    settings = config_mod.OrderServiceSettings(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    now = datetime.now(UTC)
    tenant = Tenant(id=uuid4(), slug="bistro", name="Bistro", currency="TRY", is_active=True)
    table = RestaurantTable(
        id=uuid4(),
        tenant_id=tenant.id,
        table_number=1,
        name="Table 1",
        capacity=4,
        status=TableStatus.AWAITING_ORDER.value,
        qr_version=1,
    )
    item = MenuItem(
        id=uuid4(),
        tenant_id=tenant.id,
        name="Kebap",
        category="Main",
        price=Decimal("100.00"),
        stock_qty=10,
        is_available=True,
        created_at=now,
        updated_at=now,
    )
    order_lifecycle = Order(
        id=uuid4(),
        tenant_id=tenant.id,
        table_id=table.id,
        source=OrderSource.WAITER.value,
        status=OrderStatus.PENDING.value,
        subtotal=Decimal("100.00"),
        created_at=now,
        updated_at=now,
    )
    order_cancel = Order(
        id=uuid4(),
        tenant_id=tenant.id,
        table_id=table.id,
        source=OrderSource.QR.value,
        status=OrderStatus.PENDING.value,
        subtotal=Decimal("100.00"),
        created_at=now,
        updated_at=now,
    )
    oi_cancel = OrderItem(
        id=uuid4(),
        tenant_id=tenant.id,
        order_id=order_cancel.id,
        menu_item_id=item.id,
        item_name=item.name,
        quantity=1,
        unit_price=Decimal("100.00"),
        line_total=Decimal("100.00"),
        created_at=now,
    )

    trace: list[str] = []
    spy_redis = _SpyRedis(trace)
    session = _TracingOrderSession(
        tenants=[tenant],
        tables=[table],
        menu_items=[item],
        orders=[order_lifecycle, order_cancel],
        order_items=[oi_cancel],
        trace=trace,
    )
    app = main_mod.create_app(
        settings,
        redis_client=spy_redis,
        db_session_factory=lambda: session,
    )

    chef_tok = create_access_token(
        user_id=uuid4(), tenant_id=tenant.id, role=UserRole.CHEF, settings=settings
    )
    waiter_tok = create_access_token(
        user_id=uuid4(), tenant_id=tenant.id, role=UserRole.WAITER, settings=settings
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for method_path, headers, json_body, expects_redis in [
            (
                f"/api/v1/orders/{order_lifecycle.id}/preparing",
                {"Authorization": f"Bearer {chef_tok}"},
                None,
                False,
            ),
            (
                f"/api/v1/orders/{order_lifecycle.id}/ready",
                {"Authorization": f"Bearer {chef_tok}"},
                None,
                True,
            ),
            (
                f"/api/v1/orders/{order_lifecycle.id}/delivered",
                {"Authorization": f"Bearer {waiter_tok}"},
                None,
                False,
            ),
            (
                f"/api/v1/orders/{order_cancel.id}/cancel",
                {"Authorization": f"Bearer {waiter_tok}"},
                {"reason": "Cancelled during test"},
                True,
            ),
        ]:
            trace.clear()
            resp = await client.patch(method_path, headers=headers, json=json_body)
            assert resp.status_code == 200, resp.text
            assert trace.index("lock:tables") < trace.index("lock:orders")
            assert "commit" in trace
            if expects_redis:
                commit_idx = trace.index("commit")
                redis_indices = [i for i, entry in enumerate(trace) if entry.startswith("redis:")]
                assert redis_indices and all(idx > commit_idx for idx in redis_indices)


@pytest.mark.asyncio
async def test_order_creation_locks_table_before_stock_and_commits_before_events() -> None:
    config_mod, main_mod = _load_order_modules()
    settings = config_mod.OrderServiceSettings(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    now = datetime.now(UTC)
    tenant = Tenant(id=uuid4(), slug="bistro", name="Bistro", currency="TRY", is_active=True)
    table = RestaurantTable(
        id=uuid4(),
        tenant_id=tenant.id,
        table_number=2,
        name="Table 2",
        capacity=4,
        status=TableStatus.EMPTY.value,
        qr_version=1,
    )
    item = MenuItem(
        id=uuid4(),
        tenant_id=tenant.id,
        name="Kebap",
        category="Main",
        price=Decimal("100.00"),
        stock_qty=20,
        is_available=True,
        created_at=now,
        updated_at=now,
    )

    trace: list[str] = []
    spy_redis = _SpyRedis(trace)
    session = _TracingOrderSession(
        tenants=[tenant],
        tables=[table],
        menu_items=[item],
        trace=trace,
    )
    app = main_mod.create_app(
        settings,
        redis_client=spy_redis,
        db_session_factory=lambda: session,
    )

    waiter_tok = create_access_token(
        user_id=uuid4(), tenant_id=tenant.id, role=UserRole.WAITER, settings=settings
    )
    qr_tok = create_qr_token(
        tenant_id=tenant.id,
        table_id=table.id,
        table_number=table.table_number,
        qr_version=table.qr_version,
        settings=settings,
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        trace.clear()
        waiter_res = await client.post(
            "/api/v1/orders",
            headers={"Authorization": f"Bearer {waiter_tok}", "Idempotency-Key": str(uuid4())},
            json={
                "table_id": str(table.id),
                "items": [{"menu_item_id": str(item.id), "quantity": 1}],
            },
        )
        assert waiter_res.status_code == 201
        assert trace.index("lock:tables") < trace.index("reserve:menu_items")
        commit_idx = trace.index("commit")
        assert all(i > commit_idx for i, e in enumerate(trace) if e.startswith("redis:"))

        trace.clear()
        qr_res = await client.post(
            f"/api/v1/qr/{qr_tok}/orders",
            headers={"Idempotency-Key": str(uuid4())},
            json={"items": [{"menu_item_id": str(item.id), "quantity": 1}]},
        )
        assert qr_res.status_code == 201
        assert trace.index("lock:tables") < trace.index("reserve:menu_items")
        commit_idx = trace.index("commit")
        assert all(i > commit_idx for i, e in enumerate(trace) if e.startswith("redis:"))
