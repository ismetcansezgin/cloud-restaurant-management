"""Unit tests for Day 11 GET /api/v1/bills/active and table preview parity (FR-2)."""

from __future__ import annotations

import importlib
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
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
JWT_SECRET = "unit-test-jwt-secret-key-32-bytes"


class _StubRedis:
    def __init__(self, *, revoked: set[str] | None = None) -> None:
        self.revoked = revoked or set()

    async def ping(self) -> bool:
        return True

    async def exists(self, key: str) -> int:
        return 1 if key in self.revoked else 0

    async def aclose(self) -> None:
        return None


@dataclass
class _FakeStore:
    tenants: list[Tenant] = field(default_factory=list)
    tables: list[RestaurantTable] = field(default_factory=list)
    orders: list[Order] = field(default_factory=list)
    order_items: list[OrderItem] = field(default_factory=list)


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

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None

    def one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None


def _matches_criteria(obj: Any, criteria: tuple[ColumnElement[Any], ...]) -> bool:
    for clause in criteria:
        if isinstance(clause, BinaryExpression):
            col_name = clause.left.name
            val = getattr(obj, col_name)
            op_name = getattr(clause.operator, "__name__", "")
            right = getattr(clause.right, "value", None)
            if op_name == "eq":
                if val != right:
                    return False
            elif op_name == "is_":
                if val is not right:
                    return False
            elif op_name == "in_op" and val not in set(right or ()):
                return False
    return True


class _FakeAsyncSession:
    """In-memory AsyncSession honoring tenant_id RLS and SQLAlchemy Select filters."""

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

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> _ExecuteResult:
        stmt_text = str(statement)
        if "set_config('app.tenant_id'" in stmt_text and params is not None:
            self.active_tenant_id = UUID(str(params["tenant_id"]))
            return _ExecuteResult([])

        assert isinstance(statement, Select), f"Unexpected statement: {statement!r}"
        froms = statement.get_final_froms()
        table_name = froms[0].name
        criteria = tuple(statement._where_criteria)

        if table_name == "tenants":
            matched = [t for t in self.store.tenants if _matches_criteria(t, criteria)]
            return _ExecuteResult([(t.tax_rate, t.currency) for t in matched])

        if table_name == "tables":
            rows = [
                t
                for t in self.store.tables
                if t.tenant_id == self.active_tenant_id and _matches_criteria(t, criteria)
            ]
            rows.sort(key=lambda t: (t.table_number, str(t.id)))
            return _ExecuteResult(rows)

        if table_name == "orders":
            rows = [
                o
                for o in self.store.orders
                if o.tenant_id == self.active_tenant_id and _matches_criteria(o, criteria)
            ]
            rows.sort(key=lambda o: (o.created_at, str(o.id)))
            return _ExecuteResult(rows)

        if table_name == "order_items":
            rows = [
                i
                for i in self.store.order_items
                if i.tenant_id == self.active_tenant_id and _matches_criteria(i, criteria)
            ]
            rows.sort(key=lambda i: (i.created_at, str(i.id)))
            return _ExecuteResult(rows)

        raise AssertionError(f"Unsupported table query in fake session: {table_name}")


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


def _auth_headers(settings: Any, *, tenant_id: UUID, role: UserRole) -> dict[str, str]:
    token = create_access_token(
        user_id=uuid4(),
        tenant_id=tenant_id,
        role=role,
        settings=settings,
    )
    return {"Authorization": f"Bearer {token}"}


def test_list_active_bills_aggregates_sorts_excludes_closed_and_matches_preview() -> None:
    config_mod, main_mod = _load_billing_modules()
    settings = config_mod.BillingReportsServiceSettings(jwt_secret_key=JWT_SECRET)

    tenant_a = Tenant(
        id=uuid4(),
        slug="bistro-istanbul",
        name="Bistro Istanbul",
        currency="TRY",
        tax_rate=Decimal("0.1000"),
    )
    tenant_b = Tenant(
        id=uuid4(),
        slug="aegean-kitchen",
        name="Aegean Kitchen",
        currency="EUR",
        tax_rate=Decimal("0.1800"),
    )

    table_5 = RestaurantTable(
        id=uuid4(),
        tenant_id=tenant_a.id,
        table_number=5,
        name="Table 5",
        capacity=4,
        status=TableStatus.OCCUPIED.value,
    )
    table_2 = RestaurantTable(
        id=uuid4(),
        tenant_id=tenant_a.id,
        table_number=2,
        name="Table 2",
        capacity=2,
        status=TableStatus.AWAITING_ORDER.value,
    )
    table_8_closed_only = RestaurantTable(
        id=uuid4(),
        tenant_id=tenant_a.id,
        table_number=8,
        name="Table 8",
        capacity=6,
        status=TableStatus.EMPTY.value,
    )
    table_b1 = RestaurantTable(
        id=uuid4(),
        tenant_id=tenant_b.id,
        table_number=1,
        name="Aegean 1",
        capacity=4,
        status=TableStatus.OCCUPIED.value,
    )

    kebap_id = uuid4()
    ayran_id = uuid4()
    t1 = datetime(2026, 12, 13, 18, 5, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 13, 18, 12, 0, tzinfo=UTC)
    t3 = datetime(2026, 12, 13, 18, 15, 0, tzinfo=UTC)

    # Table 5: 2 ready/delivered orders -> can_close=True, subtotal=450.00, tax=45.00, total=495.00
    o5_1 = Order(
        id=uuid4(),
        tenant_id=tenant_a.id,
        table_id=table_5.id,
        source=OrderSource.QR.value,
        status=OrderStatus.READY.value,
        subtotal=Decimal("360.00"),
        created_at=t1,
    )
    o5_2 = Order(
        id=uuid4(),
        tenant_id=tenant_a.id,
        table_id=table_5.id,
        source=OrderSource.WAITER.value,
        status=OrderStatus.DELIVERED.value,
        subtotal=Decimal("90.00"),
        created_at=t3,
    )
    # Table 2: 1 ready + 1 preparing -> can_close=False, unready_order_count=1
    o2_1 = Order(
        id=uuid4(),
        tenant_id=tenant_a.id,
        table_id=table_2.id,
        source=OrderSource.WAITER.value,
        status=OrderStatus.READY.value,
        subtotal=Decimal("180.00"),
        created_at=t1,
    )
    o2_2 = Order(
        id=uuid4(),
        tenant_id=tenant_a.id,
        table_id=table_2.id,
        source=OrderSource.QR.value,
        status=OrderStatus.PREPARING.value,
        subtotal=Decimal("30.00"),
        created_at=t2,
    )
    # Table 8: only cancelled + paid -> excluded from /active
    o8_cancelled = Order(
        id=uuid4(),
        tenant_id=tenant_a.id,
        table_id=table_8_closed_only.id,
        source=OrderSource.QR.value,
        status=OrderStatus.CANCELLED.value,
        subtotal=Decimal("180.00"),
        created_at=t1,
    )
    o8_paid = Order(
        id=uuid4(),
        tenant_id=tenant_a.id,
        table_id=table_8_closed_only.id,
        bill_id=uuid4(),
        source=OrderSource.WAITER.value,
        status=OrderStatus.PAID.value,
        subtotal=Decimal("180.00"),
        created_at=t2,
    )
    # Tenant B order -> must never leak to Tenant A
    ob_1 = Order(
        id=uuid4(),
        tenant_id=tenant_b.id,
        table_id=table_b1.id,
        source=OrderSource.QR.value,
        status=OrderStatus.READY.value,
        subtotal=Decimal("100.00"),
        created_at=t1,
    )

    store = _FakeStore(
        tenants=[tenant_a, tenant_b],
        tables=[table_5, table_2, table_8_closed_only, table_b1],
        orders=[o5_1, o5_2, o2_1, o2_2, o8_cancelled, o8_paid, ob_1],
        order_items=[
            OrderItem(
                id=uuid4(),
                tenant_id=tenant_a.id,
                order_id=o5_1.id,
                menu_item_id=kebap_id,
                item_name="Adana Kebap",
                quantity=2,
                unit_price=Decimal("180.00"),
                line_total=Decimal("360.00"),
                created_at=t1,
            ),
            OrderItem(
                id=uuid4(),
                tenant_id=tenant_a.id,
                order_id=o5_2.id,
                menu_item_id=ayran_id,
                item_name="Ayran",
                quantity=3,
                unit_price=Decimal("30.00"),
                line_total=Decimal("90.00"),
                created_at=t3,
            ),
            OrderItem(
                id=uuid4(),
                tenant_id=tenant_a.id,
                order_id=o2_1.id,
                menu_item_id=kebap_id,
                item_name="Adana Kebap",
                quantity=1,
                unit_price=Decimal("180.00"),
                line_total=Decimal("180.00"),
                created_at=t1,
            ),
            OrderItem(
                id=uuid4(),
                tenant_id=tenant_a.id,
                order_id=o2_2.id,
                menu_item_id=ayran_id,
                item_name="Ayran",
                quantity=1,
                unit_price=Decimal("30.00"),
                line_total=Decimal("30.00"),
                created_at=t2,
            ),
            OrderItem(
                id=uuid4(),
                tenant_id=tenant_b.id,
                order_id=ob_1.id,
                menu_item_id=uuid4(),
                item_name="Meze Platter",
                quantity=1,
                unit_price=Decimal("100.00"),
                line_total=Decimal("100.00"),
                created_at=t1,
            ),
        ],
    )

    app = main_mod.create_app(
        settings,
        redis_client=_StubRedis(),
        db_session_factory=lambda: _FakeAsyncSession(store),
    )

    with TestClient(app) as client:
        cashier_headers = _auth_headers(settings, tenant_id=tenant_a.id, role=UserRole.CASHIER)
        res = client.get("/api/v1/bills/active", headers=cashier_headers)
        assert res.status_code == 200
        tables_payload = res.json()["tables"]
        assert [row["table_number"] for row in tables_payload] == [2, 5]

        # Table 2 assertions
        row_2 = tables_payload[0]
        assert row_2 == {
            "table_id": str(table_2.id),
            "table_number": 2,
            "table_name": "Table 2",
            "table_status": "awaiting_order",
            "open_order_count": 2,
            "unready_order_count": 1,
            "can_close": False,
            "subtotal": "210.00",
            "tax_rate": "0.10",
            "tax_amount": "21.00",
            "grand_total": "231.00",
            "currency": "TRY",
            "last_order_at": "2026-12-13T18:12:00Z",
        }

        # Table 5 assertions
        row_5 = tables_payload[1]
        assert row_5 == {
            "table_id": str(table_5.id),
            "table_number": 5,
            "table_name": "Table 5",
            "table_status": "occupied",
            "open_order_count": 2,
            "unready_order_count": 0,
            "can_close": True,
            "subtotal": "450.00",
            "tax_rate": "0.10",
            "tax_amount": "45.00",
            "grand_total": "495.00",
            "currency": "TRY",
            "last_order_at": "2026-12-13T18:15:00Z",
        }

        # Exact parity between /bills/active summary and /bills/table/{table_id} preview
        for active_row in tables_payload:
            preview_res = client.get(
                f"/api/v1/bills/table/{active_row['table_id']}",
                headers=cashier_headers,
            )
            assert preview_res.status_code == 200
            preview = preview_res.json()
            assert preview["subtotal"] == active_row["subtotal"]
            assert preview["tax_rate"] == active_row["tax_rate"]
            assert preview["tax_amount"] == active_row["tax_amount"]
            assert preview["grand_total"] == active_row["grand_total"]
            assert preview["currency"] == active_row["currency"]
            assert preview["can_close"] == active_row["can_close"]
            assert len(preview["orders"]) == active_row["open_order_count"]
            assert len(preview["blocking_orders"]) == active_row["unready_order_count"]

        # Tenant B sees only its own active table with EUR + 18% tax
        tenant_b_headers = _auth_headers(settings, tenant_id=tenant_b.id, role=UserRole.MANAGER)
        res_b = client.get("/api/v1/bills/active", headers=tenant_b_headers)
        assert res_b.status_code == 200
        assert len(res_b.json()["tables"]) == 1
        assert res_b.json()["tables"][0]["table_id"] == str(table_b1.id)
        assert res_b.json()["tables"][0]["tax_rate"] == "0.18"
        assert res_b.json()["tables"][0]["tax_amount"] == "18.00"
        assert res_b.json()["tables"][0]["grand_total"] == "118.00"
        assert res_b.json()["tables"][0]["currency"] == "EUR"


def test_list_active_bills_rbac_and_empty_state() -> None:
    config_mod, main_mod = _load_billing_modules()
    settings = config_mod.BillingReportsServiceSettings(jwt_secret_key=JWT_SECRET)
    tenant_id = uuid4()
    store = _FakeStore()

    app = main_mod.create_app(
        settings,
        redis_client=_StubRedis(),
        db_session_factory=lambda: _FakeAsyncSession(store),
    )

    with TestClient(app) as client:
        # Unauthenticated -> 401
        assert client.get("/api/v1/bills/active").status_code == 401

        # Waiter and Chef -> 403 Forbidden (only cashier and manager allowed per §6.2)
        for denied_role in (UserRole.WAITER, UserRole.CHEF):
            headers = _auth_headers(settings, tenant_id=tenant_id, role=denied_role)
            res = client.get("/api/v1/bills/active", headers=headers)
            assert res.status_code == 403

        # Cashier and Manager -> 200 OK with empty tables list
        for allowed_role in (UserRole.CASHIER, UserRole.MANAGER):
            headers = _auth_headers(settings, tenant_id=tenant_id, role=allowed_role)
            res = client.get("/api/v1/bills/active", headers=headers)
            assert res.status_code == 200
            assert res.json() == {"tables": []}
