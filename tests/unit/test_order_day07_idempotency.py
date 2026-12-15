"""Unit tests for Day 07 POST /api/v1/orders validation & PostgreSQL idempotency replay."""

from __future__ import annotations

import importlib
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import ModuleType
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
    RestaurantTable,
    TableStatus,
    Tenant,
    UserRole,
)
from shared.security import create_access_token

ROOT_DIR = Path(__file__).resolve().parents[2]


class _FakeScalarSequence:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)


class _FakeMappingSequence:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def first(self) -> dict[str, Any] | None:
        return self._rows[0] if self._rows else None


class _FakeExecuteResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None

    def scalars(self) -> _FakeScalarSequence:
        return _FakeScalarSequence(self._rows)

    def mappings(self) -> _FakeMappingSequence:
        mapping_rows = [dict(row) for row in self._rows if isinstance(row, dict)]
        return _FakeMappingSequence(mapping_rows)


class _InMemoryOrderSession:
    """AsyncSession double enforcing RLS and tracking orders, stock, audit logs, and keys."""

    def __init__(
        self,
        tenants: list[Tenant],
        tables: list[RestaurantTable],
        menu_items: list[MenuItem],
        idempotency_keys: list[IdempotencyKey] | None = None,
    ) -> None:
        self._tenants = tenants
        self._tables = tables
        self._menu_items = menu_items
        self.idempotency_keys: list[IdempotencyKey] = list(idempotency_keys or [])
        self.orders: list[Order] = []
        self.order_items: list[OrderItem] = []
        self.audit_logs: list[dict[str, Any]] = []
        self.advisory_locks: list[str] = []
        self.stock_update_order: list[UUID] = []
        self._pending_add: list[Any] = []
        self._pending_delete: list[Any] = []
        self._pending_audit_logs: list[dict[str, Any]] = []
        self._table_snapshot: dict[UUID, tuple[str, Any]] = {}
        self._menu_snapshot: dict[UUID, tuple[int, Any]] = {}
        self.bound_tenant_id: str | None = None

    def add(self, instance: Any) -> None:
        self._pending_add.append(instance)

    def add_all(self, instances: list[Any]) -> None:
        self._pending_add.extend(instances)

    async def delete(self, instance: Any) -> None:
        self._pending_delete.append(instance)

    async def flush(self) -> None:
        for obj in self._pending_delete:
            if isinstance(obj, IdempotencyKey) and obj in self.idempotency_keys:
                self.idempotency_keys.remove(obj)
        self._pending_delete.clear()

        for obj in self._pending_add:
            if isinstance(obj, Order) and obj not in self.orders:
                self.orders.append(obj)
            elif isinstance(obj, OrderItem) and obj not in self.order_items:
                self.order_items.append(obj)
            elif isinstance(obj, IdempotencyKey) and obj not in self.idempotency_keys:
                self.idempotency_keys.append(obj)
        self._pending_add.clear()

        if self._pending_audit_logs:
            self.audit_logs.extend(self._pending_audit_logs)
            self._pending_audit_logs.clear()

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
        sql = str(statement)
        if "set_config('app.tenant_id'" in sql and params is not None:
            self.bound_tenant_id = str(params["tenant_id"])
            return _FakeExecuteResult([])

        if "pg_advisory_xact_lock" in sql and params is not None:
            self.advisory_locks.append(str(params["lock_key"]))
            return _FakeExecuteResult([])

        if "UPDATE menu_items" in sql and params is not None:
            return _FakeExecuteResult(self._reserve_menu_item_stock(params))

        if "INSERT INTO audit_logs" in sql and params is not None:
            self._pending_audit_logs.append(dict(params))
            return _FakeExecuteResult([])

        column_descriptions = getattr(statement, "column_descriptions", None)
        first_desc = column_descriptions[0] if column_descriptions else {}
        entity = first_desc.get("entity")
        expr = first_desc.get("expr")

        if entity is Tenant and getattr(expr, "name", None) == "currency":
            criteria = self._extract_criteria(statement)
            target_id = criteria.get("id")
            return _FakeExecuteResult([t.currency for t in self._tenants if t.id == target_id])

        if entity is IdempotencyKey:
            return _FakeExecuteResult(self._match_idempotency_keys(statement))

        if entity is RestaurantTable:
            return _FakeExecuteResult(self._match_tables(statement))

        if entity is MenuItem:
            matched = self._match_menu_items(statement)
            if getattr(expr, "name", None) == "id":
                return _FakeExecuteResult([item.id for item in matched])
            return _FakeExecuteResult(matched)

        raise AssertionError(f"Unexpected statement in test double: {sql}")

    def _reserve_menu_item_stock(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        if self.bound_tenant_id is None:
            return []
        target_id = params["item_id"]
        target_tenant = str(params["tenant_id"])
        qty = int(params["qty"])
        self.stock_update_order.append(UUID(str(target_id)))
        if target_tenant != self.bound_tenant_id:
            return []
        for item in self._menu_items:
            if (
                item.id == target_id
                and str(item.tenant_id) == self.bound_tenant_id
                and item.is_available
                and item.stock_qty >= qty
            ):
                item.stock_qty -= qty
                item.updated_at = params["now"]
                return [
                    {
                        "id": item.id,
                        "name": item.name,
                        "price": item.price,
                        "stock_qty": item.stock_qty,
                    }
                ]
        return []

    def _extract_criteria(self, statement: Any) -> dict[str, Any]:
        values: dict[str, Any] = {}
        for criterion in getattr(statement, "_where_criteria", ()):
            left = getattr(criterion, "left", None)
            right = getattr(criterion, "right", None)
            col_name = getattr(left, "name", None)
            if col_name is not None and hasattr(right, "value"):
                values[col_name] = right.value
        return values

    def _match_idempotency_keys(self, statement: Any) -> list[IdempotencyKey]:
        if self.bound_tenant_id is None:
            return []
        criteria = self._extract_criteria(statement)
        return [
            row
            for row in self.idempotency_keys
            if str(row.tenant_id) == self.bound_tenant_id
            and ("tenant_id" not in criteria or row.tenant_id == criteria["tenant_id"])
            and ("key" not in criteria or row.key == criteria["key"])
        ]

    def _match_tables(self, statement: Any) -> list[RestaurantTable]:
        if self.bound_tenant_id is None:
            return []
        criteria = self._extract_criteria(statement)
        return [
            tbl
            for tbl in self._tables
            if str(tbl.tenant_id) == self.bound_tenant_id
            and ("id" not in criteria or tbl.id == criteria["id"])
            and ("tenant_id" not in criteria or tbl.tenant_id == criteria["tenant_id"])
        ]

    def _match_menu_items(self, statement: Any) -> list[MenuItem]:
        if self.bound_tenant_id is None:
            return []
        criteria = self._extract_criteria(statement)
        id_filter = criteria.get("id")
        matched: list[MenuItem] = []
        for item in self._menu_items:
            if str(item.tenant_id) != self.bound_tenant_id:
                continue
            if id_filter is not None:
                if isinstance(id_filter, (list, tuple, set)):
                    if item.id not in id_filter:
                        continue
                elif item.id != id_filter:
                    continue
            matched.append(item)
        return matched

    async def __aenter__(self) -> _InMemoryOrderSession:
        self.bound_tenant_id = None
        self._pending_add = []
        self._pending_delete = []
        self._pending_audit_logs = []
        self._table_snapshot = {tbl.id: (tbl.status, tbl.updated_at) for tbl in self._tables}
        self._menu_snapshot = {
            item.id: (item.stock_qty, item.updated_at) for item in self._menu_items
        }
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if exc_type is not None:
            self._pending_add.clear()
            self._pending_delete.clear()
            self._pending_audit_logs.clear()
            for tbl in self._tables:
                if tbl.id in self._table_snapshot:
                    tbl.status, tbl.updated_at = self._table_snapshot[tbl.id]
            for item in self._menu_items:
                if item.id in self._menu_snapshot:
                    item.stock_qty, item.updated_at = self._menu_snapshot[item.id]
        else:
            await self.flush()
        self.bound_tenant_id = None

    def begin(self) -> _InMemoryOrderSession:
        return self


def _load_order_app_modules() -> tuple[ModuleType, ModuleType]:
    service_path = ROOT_DIR / "services" / "order-service"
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


@pytest.mark.asyncio
async def test_create_order_rbac_validation_and_sold_out_guards() -> None:
    config_mod, main_mod = _load_order_app_modules()
    settings = config_mod.OrderServiceSettings(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    now = datetime.now(UTC)
    tenant_a = Tenant(id=uuid4(), slug="bistro", name="Bistro", currency="TRY", is_active=True)
    tenant_b = Tenant(id=uuid4(), slug="aegean", name="Aegean", currency="TRY", is_active=True)

    table_a = RestaurantTable(
        id=uuid4(),
        tenant_id=tenant_a.id,
        table_number=5,
        name="Table 5",
        capacity=4,
        status=TableStatus.EMPTY.value,
        qr_version=1,
    )
    table_b = RestaurantTable(
        id=uuid4(),
        tenant_id=tenant_b.id,
        table_number=1,
        name="Table 1",
        capacity=4,
        status=TableStatus.EMPTY.value,
        qr_version=1,
    )
    kebap = MenuItem(
        id=uuid4(),
        tenant_id=tenant_a.id,
        name="Adana Kebap",
        category="Main Course",
        price=Decimal("180.00"),
        stock_qty=3,
        is_available=True,
        created_at=now,
        updated_at=now,
    )
    sold_out_dish = MenuItem(
        id=uuid4(),
        tenant_id=tenant_a.id,
        name="Lamb Shank",
        category="Main Course",
        price=Decimal("320.00"),
        stock_qty=0,
        is_available=True,
        created_at=now,
        updated_at=now,
    )
    tenant_b_dish = MenuItem(
        id=uuid4(),
        tenant_id=tenant_b.id,
        name="Sea Bass",
        category="Main Course",
        price=Decimal("240.00"),
        stock_qty=10,
        is_available=True,
        created_at=now,
        updated_at=now,
    )

    session = _InMemoryOrderSession(
        [tenant_a, tenant_b],
        [table_a, table_b],
        [kebap, sold_out_dish, tenant_b_dish],
    )
    app = main_mod.create_app(
        settings,
        redis_client=InMemoryRedis(),
        db_session_factory=lambda: session,
    )

    waiter_token = create_access_token(
        user_id=uuid4(), tenant_id=tenant_a.id, role=UserRole.WAITER, settings=settings
    )
    chef_token = create_access_token(
        user_id=uuid4(), tenant_id=tenant_a.id, role=UserRole.CHEF, settings=settings
    )
    cashier_token = create_access_token(
        user_id=uuid4(), tenant_id=tenant_a.id, role=UserRole.CASHIER, settings=settings
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Unauthenticated -> 401
        unauth = await client.post(
            "/api/v1/orders",
            headers={"Idempotency-Key": str(uuid4())},
            json={
                "table_id": str(table_a.id),
                "items": [{"menu_item_id": str(kebap.id), "quantity": 1}],
            },
        )
        assert unauth.status_code == 401

        # Chef / Cashier -> 403 Forbidden
        for forbidden_tok in (chef_token, cashier_token):
            forbidden = await client.post(
                "/api/v1/orders",
                headers={
                    "Authorization": f"Bearer {forbidden_tok}",
                    "Idempotency-Key": str(uuid4()),
                },
                json={
                    "table_id": str(table_a.id),
                    "items": [{"menu_item_id": str(kebap.id), "quantity": 1}],
                },
            )
            assert forbidden.status_code == 403

        waiter_headers = {"Authorization": f"Bearer {waiter_token}"}

        # Cross-tenant table or cross-tenant menu item -> 404
        cross_table = await client.post(
            "/api/v1/orders",
            headers={**waiter_headers, "Idempotency-Key": str(uuid4())},
            json={
                "table_id": str(table_b.id),
                "items": [{"menu_item_id": str(kebap.id), "quantity": 1}],
            },
        )
        assert cross_table.status_code == 404

        cross_item = await client.post(
            "/api/v1/orders",
            headers={**waiter_headers, "Idempotency-Key": str(uuid4())},
            json={
                "table_id": str(table_a.id),
                "items": [{"menu_item_id": str(tenant_b_dish.id), "quantity": 1}],
            },
        )
        assert cross_item.status_code == 404

        # Zero stock item -> 400 with exact sold-out JSON payload
        sold_out_res = await client.post(
            "/api/v1/orders",
            headers={**waiter_headers, "Idempotency-Key": str(uuid4())},
            json={
                "table_id": str(table_a.id),
                "items": [{"menu_item_id": str(sold_out_dish.id), "quantity": 1}],
            },
        )
        assert sold_out_res.status_code == 400
        assert sold_out_res.json() == {
            "detail": "This item is currently sold out",
            "menu_item_id": str(sold_out_dish.id),
        }

        # Combined split lines exceeding stock_qty (2 + 2 > 3) also rejected with 400
        split_over = await client.post(
            "/api/v1/orders",
            headers={**waiter_headers, "Idempotency-Key": str(uuid4())},
            json={
                "table_id": str(table_a.id),
                "items": [
                    {"menu_item_id": str(kebap.id), "quantity": 2, "notes": "Spicy"},
                    {"menu_item_id": str(kebap.id), "quantity": 2, "notes": "No onions"},
                ],
            },
        )
        assert split_over.status_code == 400
        assert split_over.json()["menu_item_id"] == str(kebap.id)
        assert len(session.orders) == 0


@pytest.mark.asyncio
async def test_create_order_idempotency_replay_conflict_and_expiry() -> None:
    config_mod, main_mod = _load_order_app_modules()
    settings = config_mod.OrderServiceSettings(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    now = datetime.now(UTC)
    tenant_a = Tenant(id=uuid4(), slug="bistro", name="Bistro", currency="TRY", is_active=True)
    table_a = RestaurantTable(
        id=uuid4(),
        tenant_id=tenant_a.id,
        table_number=5,
        name="Table 5",
        capacity=4,
        status=TableStatus.EMPTY.value,
        qr_version=1,
    )
    kebap = MenuItem(
        id=uuid4(),
        tenant_id=tenant_a.id,
        name="Adana Kebap",
        category="Main Course",
        price=Decimal("180.00"),
        stock_qty=20,
        is_available=True,
        created_at=now,
        updated_at=now,
    )
    ayran = MenuItem(
        id=uuid4(),
        tenant_id=tenant_a.id,
        name="Ayran",
        category="Drink",
        price=Decimal("30.00"),
        stock_qty=50,
        is_available=True,
        created_at=now,
        updated_at=now,
    )

    expired_key = str(uuid4())
    expired_row = IdempotencyKey(
        id=uuid4(),
        tenant_id=tenant_a.id,
        key=expired_key,
        endpoint="/api/v1/orders",
        request_hash="stale-hash",
        response_status=201,
        response_body={"order_id": str(uuid4())},
        created_at=now - timedelta(hours=25),
        expires_at=now - timedelta(hours=1),
    )

    session = _InMemoryOrderSession(
        [tenant_a],
        [table_a],
        [kebap, ayran],
        idempotency_keys=[expired_row],
    )
    app = main_mod.create_app(
        settings,
        redis_client=InMemoryRedis(),
        db_session_factory=lambda: session,
    )

    manager_token = create_access_token(
        user_id=uuid4(), tenant_id=tenant_a.id, role=UserRole.MANAGER, settings=settings
    )
    idem_key = str(uuid4())
    payload = {
        "table_id": str(table_a.id),
        "items": [
            {"menu_item_id": str(kebap.id), "quantity": 2, "notes": "  No onions  "},
            {"menu_item_id": str(ayran.id), "quantity": 1},
        ],
    }

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. First POST creates 1 Order, 2 OrderItems, and 1 IdempotencyKey row
        first = await client.post(
            "/api/v1/orders",
            headers={"Authorization": f"Bearer {manager_token}", "Idempotency-Key": idem_key},
            json=payload,
        )
        assert first.status_code == 201
        first_body = first.json()
        assert first_body["source"] == "waiter"
        assert first_body["status"] == "pending"
        assert first_body["table_number"] == 5
        assert first_body["subtotal"] == "390.00"
        assert first_body["currency"] == "TRY"
        assert first_body["message"] == "Order sent to kitchen"
        assert first_body["items"][0]["unit_price"] == "180.00"
        assert first_body["items"][0]["line_total"] == "360.00"
        assert first.headers["Idempotency-Key"] == idem_key
        assert f"idempotency:{tenant_a.id}:{idem_key}" in session.advisory_locks
        assert len(session.orders) == 1
        assert len(session.order_items) == 2

        # 2. Retry with reordered identical cart -> replays exact 201 JSON, zero duplicate rows
        reordered_payload = {
            "table_id": str(table_a.id),
            "items": [
                {"menu_item_id": str(ayran.id), "quantity": 1, "notes": "   "},
                {"menu_item_id": str(kebap.id), "quantity": 2, "notes": "No onions"},
            ],
        }
        replay = await client.post(
            "/api/v1/orders",
            headers={"Authorization": f"Bearer {manager_token}", "Idempotency-Key": idem_key},
            json=reordered_payload,
        )
        assert replay.status_code == 201
        assert replay.json() == first_body
        assert len(session.orders) == 1
        assert len(session.order_items) == 2

        # 3. Same Idempotency-Key + different payload -> 409 Conflict
        conflict = await client.post(
            "/api/v1/orders",
            headers={"Authorization": f"Bearer {manager_token}", "Idempotency-Key": idem_key},
            json={
                "table_id": str(table_a.id),
                "items": [{"menu_item_id": str(kebap.id), "quantity": 3}],
            },
        )
        assert conflict.status_code == 409
        assert conflict.json() == {
            "detail": "Idempotency-Key already used with a different request payload."
        }
        assert len(session.orders) == 1

        # 4. Expired IdempotencyKey row is deleted cleanly and replaced on new request
        fresh = await client.post(
            "/api/v1/orders",
            headers={"Authorization": f"Bearer {manager_token}", "Idempotency-Key": expired_key},
            json=payload,
        )
        assert fresh.status_code == 201
        assert UUID(fresh.json()["order_id"]) != UUID(first_body["order_id"])
        assert len(session.orders) == 2
        assert expired_row not in session.idempotency_keys
