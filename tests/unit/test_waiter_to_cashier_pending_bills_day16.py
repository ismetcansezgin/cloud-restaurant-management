"""Unit tests for Day 16 Waiter order totals appearing immediately in Cashier pending-bills view."""

from __future__ import annotations

import importlib
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from sqlalchemy.sql.elements import BinaryExpression, ColumnElement
from sqlalchemy.sql.selectable import Select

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
BILLING_DIR = ROOT_DIR / "services" / "billing-reports-service"
JWT_SECRET = "unit-test-day16-jwt-secret-32bytes"


class _StubRedis:
    async def ping(self) -> bool:
        return True

    async def exists(self, key: str) -> int:
        del key
        return 0

    async def publish(self, channel: str, message: str) -> int:
        del channel, message
        return 1

    async def aclose(self) -> None:
        return None


@dataclass
class _FakeStore:
    tenants: list[Tenant] = field(default_factory=list)
    tables: list[RestaurantTable] = field(default_factory=list)
    orders: list[Order] = field(default_factory=list)
    order_items: list[OrderItem] = field(default_factory=list)
    bills: list[Any] = field(default_factory=list)
    audit_logs: list[Any] = field(default_factory=list)


class _ScalarResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)

    def one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None


class _ExecuteResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _ScalarResult:
        return _ScalarResult(self._rows)

    def scalar_one(self) -> Any:
        return self._rows[0]

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None

    def one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None

    def all(self) -> list[Any]:
        return list(self._rows)


def _matches_criteria(obj: Any, criteria: tuple[ColumnElement[Any], ...]) -> bool:
    for clause in criteria:
        if isinstance(clause, BinaryExpression):
            col_name = clause.left.name
            val = getattr(obj, col_name)
            op_name = getattr(clause.operator, "__name__", "")
            right = getattr(clause.right, "value", None)
            if op_name == "eq" and val != right:
                return False
            if op_name == "is_" and val is not right:
                return False
            if op_name == "in_op" and val not in set(right or ()):
                return False
    return True


class _FakeAsyncSession:
    def __init__(self, store: _FakeStore) -> None:
        self.store = store
        self.active_tenant_id: UUID | None = None

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[None]:
        yield

    async def __aenter__(self) -> _FakeAsyncSession:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    def add(self, obj: Any) -> None:
        table_name = getattr(obj, "__tablename__", "")
        if table_name == "bills":
            self.store.bills.append(obj)
        elif table_name == "audit_logs":
            self.store.audit_logs.append(obj)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        return None

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> _ExecuteResult:
        stmt_text = str(statement)
        if "set_config('app.tenant_id'" in stmt_text and params is not None:
            self.active_tenant_id = UUID(str(params["tenant_id"]))
            return _ExecuteResult([])

        if "INSERT INTO audit_logs" in stmt_text:
            self.store.audit_logs.append(params)
            return _ExecuteResult([])

        assert isinstance(statement, Select), f"Unexpected statement: {statement!r}"
        froms = statement.get_final_froms()
        primary = froms[0]
        table_name = primary.left.name if hasattr(primary, "left") else primary.name
        criteria = tuple(statement._where_criteria)

        if table_name == "tenants":
            matched = [t for t in self.store.tenants if _matches_criteria(t, criteria)]
            return _ExecuteResult([(t.tax_rate, t.currency) for t in matched])

        if table_name == "tables":
            matched = [
                t
                for t in self.store.tables
                if t.tenant_id == self.active_tenant_id and _matches_criteria(t, criteria)
            ]
            matched.sort(key=lambda t: (t.table_number, str(t.id)))
            return _ExecuteResult(matched)

        if table_name == "orders":
            matched = [
                o
                for o in self.store.orders
                if o.tenant_id == self.active_tenant_id and _matches_criteria(o, criteria)
            ]
            matched.sort(key=lambda o: (o.created_at, str(o.id)))
            return _ExecuteResult(matched)

        if table_name == "order_items":
            matched = [
                i
                for i in self.store.order_items
                if i.tenant_id == self.active_tenant_id and _matches_criteria(i, criteria)
            ]
            matched.sort(key=lambda i: (i.created_at, str(i.id)))
            return _ExecuteResult(matched)

        if table_name == "bills":
            if "count(" in stmt_text.lower():
                matched = [
                    b
                    for b in self.store.bills
                    if b.tenant_id == self.active_tenant_id and _matches_criteria(b, criteria)
                ]
                return _ExecuteResult([len(matched)])
            table_map = {t.id: t for t in self.store.tables}
            rows = [
                (b, table_map[b.table_id].table_number, table_map[b.table_id].name)
                for b in self.store.bills
                if b.tenant_id == self.active_tenant_id and _matches_criteria(b, criteria)
            ]
            return _ExecuteResult(rows)

        raise AssertionError(f"Unhandled table in fake session: {table_name!r}")


def _load_billing_modules() -> tuple[ModuleType, ModuleType]:
    for name in [k for k in sys.modules if k == "app" or k.startswith("app.")]:
        sys.modules.pop(name, None)
    sys.path.insert(0, str(BILLING_DIR))
    try:
        config_mod = importlib.import_module("app.config")
        main_mod = importlib.import_module("app.main")
        return config_mod, main_mod
    finally:
        if sys.path and sys.path[0] == str(BILLING_DIR):
            sys.path.pop(0)


def _auth_header(settings: Any, *, tenant_id: UUID, role: UserRole) -> dict[str, str]:
    token = create_access_token(
        user_id=uuid4(),
        tenant_id=tenant_id,
        role=role,
        settings=settings,
    )
    return {"Authorization": f"Bearer {token}"}


def test_day16_waiter_order_progression_appears_immediately_in_cashier_pending_bills() -> None:
    config_mod, main_mod = _load_billing_modules()
    settings = config_mod.BillingReportsServiceSettings(jwt_secret_key=JWT_SECRET)

    tenant_id = uuid4()
    other_tenant_id = uuid4()
    table_id = uuid4()
    waiter_id = uuid4()
    item_kebap_id = uuid4()
    item_ayran_id = uuid4()
    item_baklava_id = uuid4()
    t0 = datetime(2026, 12, 18, 18, 0, 0, tzinfo=UTC)

    table = RestaurantTable(
        id=table_id,
        tenant_id=tenant_id,
        table_number=5,
        name="Window 5",
        capacity=4,
        status=TableStatus.EMPTY.value,
        qr_version=1,
        created_at=t0,
        updated_at=t0,
    )
    store = _FakeStore(
        tenants=[
            Tenant(
                id=tenant_id,
                name="Bistro Istanbul",
                slug="bistro-istanbul",
                tax_rate=Decimal("0.10"),
                currency="TRY",
                is_active=True,
                created_at=t0,
                updated_at=t0,
            ),
            Tenant(
                id=other_tenant_id,
                name="Aegean Grill",
                slug="aegean-grill",
                tax_rate=Decimal("0.10"),
                currency="TRY",
                is_active=True,
                created_at=t0,
                updated_at=t0,
            ),
        ],
        tables=[table],
    )

    app = main_mod.create_app(
        settings,
        redis_client=_StubRedis(),
        db_session_factory=lambda: _FakeAsyncSession(store),
    )
    cashier_headers = _auth_header(settings, tenant_id=tenant_id, role=UserRole.CASHIER)
    waiter_headers = _auth_header(settings, tenant_id=tenant_id, role=UserRole.WAITER)
    other_cashier_headers = _auth_header(
        settings, tenant_id=other_tenant_id, role=UserRole.CASHIER
    )

    with TestClient(app) as client:
        # 0. Initially empty: no active bills and zero table preview, both no-store
        empty_active = client.get("/api/v1/bills/active", headers=cashier_headers)
        assert empty_active.status_code == 200
        assert empty_active.headers.get("cache-control") == "no-store"
        assert empty_active.json() == {"tables": []}

        empty_preview = client.get(f"/api/v1/bills/table/{table_id}", headers=waiter_headers)
        assert empty_preview.status_code == 200
        assert empty_preview.headers.get("cache-control") == "no-store"
        assert empty_preview.json()["grand_total"] == "0.00"
        assert empty_preview.json()["can_close"] is False

        # 1. Waiter submits Order #1 (2x Adana Kebap @ 240.00 + 2x Ayran @ 45.00 = 570.00)
        order_1_id = uuid4()
        order_1 = Order(
            id=order_1_id,
            tenant_id=tenant_id,
            table_id=table_id,
            created_by_user_id=waiter_id,
            source=OrderSource.WAITER.value,
            status=OrderStatus.PENDING.value,
            bill_id=None,
            created_at=t0 + timedelta(seconds=10),
            updated_at=t0 + timedelta(seconds=10),
        )
        store.orders.append(order_1)
        store.order_items.extend(
            [
                OrderItem(
                    id=uuid4(),
                    tenant_id=tenant_id,
                    order_id=order_1_id,
                    menu_item_id=item_kebap_id,
                    item_name="Adana Kebap",
                    quantity=2,
                    unit_price=Decimal("240.00"),
                    line_total=Decimal("480.00"),
                    created_at=t0 + timedelta(seconds=10),
                ),
                OrderItem(
                    id=uuid4(),
                    tenant_id=tenant_id,
                    order_id=order_1_id,
                    menu_item_id=item_ayran_id,
                    item_name="Ayran",
                    quantity=2,
                    unit_price=Decimal("45.00"),
                    line_total=Decimal("90.00"),
                    created_at=t0 + timedelta(seconds=10),
                ),
            ]
        )
        table.status = TableStatus.AWAITING_ORDER.value

        # Cashier immediately sees Table 5 in pending bills (570.00 + 57.00 = 627.00)
        active_1 = client.get("/api/v1/bills/active", headers=cashier_headers)
        assert active_1.status_code == 200
        assert active_1.headers.get("cache-control") == "no-store"
        tables_1 = active_1.json()["tables"]
        assert len(tables_1) == 1
        assert tables_1[0] == {
            "table_id": str(table_id),
            "table_number": 5,
            "table_name": "Window 5",
            "table_status": "awaiting_order",
            "open_order_count": 1,
            "unready_order_count": 1,
            "subtotal": "570.00",
            "tax_rate": "0.10",
            "tax_amount": "57.00",
            "grand_total": "627.00",
            "currency": "TRY",
            "can_close": False,
            "last_order_at": "2026-12-18T18:00:10Z",
        }

        # Waiter and Cashier previews agree to the cent
        preview_1 = client.get(f"/api/v1/bills/table/{table_id}", headers=waiter_headers)
        assert preview_1.status_code == 200
        assert preview_1.json()["grand_total"] == "627.00"
        assert len(preview_1.json()["blocking_orders"]) == 1

        # Tenant B Cashier never sees Tenant A's pending bill
        other_active = client.get("/api/v1/bills/active", headers=other_cashier_headers)
        assert other_active.status_code == 200
        assert other_active.json() == {"tables": []}

        # 2. Waiter adds Order #2 (1x Adana Kebap @ 240.00 + 1x Baklava @ 155.50 = 395.50)
        order_2_id = uuid4()
        order_2 = Order(
            id=order_2_id,
            tenant_id=tenant_id,
            table_id=table_id,
            created_by_user_id=waiter_id,
            source=OrderSource.WAITER.value,
            status=OrderStatus.PENDING.value,
            bill_id=None,
            created_at=t0 + timedelta(seconds=30),
            updated_at=t0 + timedelta(seconds=30),
        )
        store.orders.append(order_2)
        store.order_items.extend(
            [
                OrderItem(
                    id=uuid4(),
                    tenant_id=tenant_id,
                    order_id=order_2_id,
                    menu_item_id=item_kebap_id,
                    item_name="Adana Kebap",
                    quantity=1,
                    unit_price=Decimal("240.00"),
                    line_total=Decimal("240.00"),
                    created_at=t0 + timedelta(seconds=30),
                ),
                OrderItem(
                    id=uuid4(),
                    tenant_id=tenant_id,
                    order_id=order_2_id,
                    menu_item_id=item_baklava_id,
                    item_name="Baklava",
                    quantity=1,
                    unit_price=Decimal("155.50"),
                    line_total=Decimal("155.50"),
                    created_at=t0 + timedelta(seconds=30),
                ),
            ]
        )

        # Combined subtotal = 965.50, 10% tax = 96.55, grand_total = 1062.05
        active_2 = client.get("/api/v1/bills/active", headers=cashier_headers)
        assert active_2.status_code == 200
        row_2 = active_2.json()["tables"][0]
        assert row_2["open_order_count"] == 2
        assert row_2["unready_order_count"] == 2
        assert row_2["subtotal"] == "965.50"
        assert row_2["tax_amount"] == "96.55"
        assert row_2["grand_total"] == "1062.05"
        assert row_2["can_close"] is False

        preview_2 = client.get(f"/api/v1/bills/table/{table_id}", headers=cashier_headers)
        by_name = {item["name"]: item for item in preview_2.json()["items"]}
        assert by_name["Adana Kebap"]["quantity"] == 3
        assert by_name["Adana Kebap"]["line_total"] == "720.00"
        assert by_name["Baklava"]["quantity"] == 1

        # 3. Order #2 cancelled -> totals immediately revert to Order #1 (627.00)
        order_2.status = OrderStatus.CANCELLED.value
        active_after_cancel = client.get("/api/v1/bills/active", headers=cashier_headers)
        row_cancel = active_after_cancel.json()["tables"][0]
        assert row_cancel["open_order_count"] == 1
        assert row_cancel["subtotal"] == "570.00"
        assert row_cancel["grand_total"] == "627.00"

        # 4. Chef marks Order #1 ready -> same total, now can_close == True
        order_1.status = OrderStatus.READY.value
        table.status = TableStatus.OCCUPIED.value
        active_ready = client.get("/api/v1/bills/active", headers=cashier_headers)
        row_ready = active_ready.json()["tables"][0]
        assert row_ready["grand_total"] == "627.00"
        assert row_ready["unready_order_count"] == 0
        assert row_ready["can_close"] is True
        assert row_ready["table_status"] == "occupied"

        # 5. Cashier closes bill -> table immediately leaves pending-bills view & appears in history
        close_res = client.post(
            "/api/v1/bills/close",
            headers=cashier_headers,
            json={"table_id": str(table_id), "payment_method": "card"},
        )
        assert close_res.status_code == 201
        assert close_res.json()["grand_total"] == "627.00"

        active_after_close = client.get("/api/v1/bills/active", headers=cashier_headers)
        assert active_after_close.status_code == 200
        assert active_after_close.json() == {"tables": []}

        history_res = client.get("/api/v1/bills/history", headers=cashier_headers)
        assert history_res.status_code == 200
        assert history_res.headers.get("cache-control") == "no-store"
        assert history_res.json()["total"] == 1
