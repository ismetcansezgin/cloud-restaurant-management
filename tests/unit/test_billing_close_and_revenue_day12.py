"""Unit tests for Day 12 close bill (Scenario 2), receipt/history, and revenue reports (FR-9)."""

from __future__ import annotations

import importlib
import json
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
from sqlalchemy.sql.selectable import Join, Select
from tests.conftest import InMemoryRedis

from shared.audit import AuditAction
from shared.models import (
    Bill,
    Order,
    OrderItem,
    OrderSource,
    OrderStatus,
    PaymentMethod,
    RestaurantTable,
    TableStatus,
    Tenant,
    UserRole,
)
from shared.redis_client import tables_channel
from shared.security import create_access_token

ROOT_DIR = Path(__file__).resolve().parents[2]
BILLING_DIR = ROOT_DIR / "services" / "billing-reports-service"
JWT_SECRET = "unit-test-jwt-secret-key-32-bytes"


@dataclass
class _FakeStore:
    tenants: list[Tenant] = field(default_factory=list)
    tables: list[RestaurantTable] = field(default_factory=list)
    orders: list[Order] = field(default_factory=list)
    order_items: list[OrderItem] = field(default_factory=list)
    bills: list[Bill] = field(default_factory=list)
    audit_logs: list[dict[str, Any]] = field(default_factory=list)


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

    def all(self) -> list[Any]:
        return list(self._rows)

    def scalar_one(self) -> Any:
        return self._rows[0]

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None

    def one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None


def _eval_clause(row_by_table: dict[str, Any], clause: ColumnElement[Any]) -> bool:
    if not isinstance(clause, BinaryExpression):
        return True
    left_table = getattr(clause.left, "table", None)
    tname = left_table.name if left_table is not None else next(iter(row_by_table))
    obj = row_by_table[tname]
    col_name = clause.left.name
    val = getattr(obj, col_name)
    op_name = getattr(clause.operator, "__name__", "")
    right = getattr(clause.right, "value", None)

    if op_name == "eq":
        return val == right
    if op_name == "ge":
        return val >= right
    if op_name == "lt":
        return val < right
    if op_name == "is_":
        return val is right
    if op_name == "in_op":
        return val in set(right or ())
    return True


def _matches_all(row_by_table: dict[str, Any], criteria: tuple[ColumnElement[Any], ...]) -> bool:
    return all(_eval_clause(row_by_table, clause) for clause in criteria)


class _FakeAsyncSession:
    """In-memory AsyncSession honoring tenant RLS, joins, counts, inserts, and commits."""

    def __init__(self, store: _FakeStore) -> None:
        self.store = store
        self.active_tenant_id: UUID | None = None
        self.committed = False

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[None]:
        yield

    async def __aenter__(self) -> _FakeAsyncSession:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    def add(self, obj: Any) -> None:
        if isinstance(obj, Bill):
            self.store.bills.append(obj)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.committed = True

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> _ExecuteResult:
        stmt_text = str(statement)
        if "set_config('app.tenant_id'" in stmt_text and params is not None:
            self.active_tenant_id = UUID(str(params["tenant_id"]))
            return _ExecuteResult([])

        if "INSERT INTO audit_logs" in stmt_text and params is not None:
            self.store.audit_logs.append(dict(params))
            return _ExecuteResult([])

        assert isinstance(statement, Select), f"Unexpected statement: {statement!r}"
        froms = statement.get_final_froms()
        criteria = tuple(statement._where_criteria)
        first_from = froms[0]

        if isinstance(first_from, Join):
            left_name = first_from.left.name
            right_name = first_from.right.name
            if left_name == "bills" and right_name == "tables":
                table_map = {
                    t.id: t for t in self.store.tables if t.tenant_id == self.active_tenant_id
                }
                joined: list[tuple[Bill, RestaurantTable]] = []
                for bill in self.store.bills:
                    if bill.tenant_id != self.active_tenant_id:
                        continue
                    tbl = table_map.get(bill.table_id)
                    if tbl is None:
                        continue
                    if _matches_all({"bills": bill, "tables": tbl}, criteria):
                        joined.append((bill, tbl))
                joined.sort(key=lambda pair: (pair[0].closed_at, str(pair[0].id)), reverse=True)
                offset = int(statement._offset or 0)
                limit = statement._limit
                sliced = (
                    joined[offset : offset + int(limit)]
                    if limit is not None
                    else joined[offset:]
                )
                if len(statement.column_descriptions) == 3:
                    return _ExecuteResult(
                        [(b, t.table_number, t.name) for b, t in sliced]
                    )
                return _ExecuteResult(sliced)

            if left_name == "order_items" and right_name == "orders":
                order_map = {
                    o.id: o for o in self.store.orders if o.tenant_id == self.active_tenant_id
                }
                matched_items: list[OrderItem] = []
                for oi in self.store.order_items:
                    if oi.tenant_id != self.active_tenant_id:
                        continue
                    order = order_map.get(oi.order_id)
                    if order is None:
                        continue
                    if _matches_all({"order_items": oi, "orders": order}, criteria):
                        matched_items.append(oi)
                matched_items.sort(key=lambda i: (i.created_at, str(i.id)))
                return _ExecuteResult(matched_items)

        table_name = first_from.name
        if table_name == "tenants":
            matched = [t for t in self.store.tenants if _matches_all({"tenants": t}, criteria)]
            return _ExecuteResult([(t.tax_rate, t.currency) for t in matched])

        if table_name == "tables":
            rows = [
                t
                for t in self.store.tables
                if t.tenant_id == self.active_tenant_id and _matches_all({"tables": t}, criteria)
            ]
            rows.sort(key=lambda t: (t.table_number, str(t.id)))
            return _ExecuteResult(rows)

        if table_name == "orders":
            rows = [
                o
                for o in self.store.orders
                if o.tenant_id == self.active_tenant_id and _matches_all({"orders": o}, criteria)
            ]
            rows.sort(key=lambda o: (o.created_at, str(o.id)))
            return _ExecuteResult(rows)

        if table_name == "order_items":
            rows = [
                i
                for i in self.store.order_items
                if i.tenant_id == self.active_tenant_id
                and _matches_all({"order_items": i}, criteria)
            ]
            rows.sort(key=lambda i: (i.created_at, str(i.id)))
            return _ExecuteResult(rows)

        if table_name == "bills":
            rows = [
                b
                for b in self.store.bills
                if b.tenant_id == self.active_tenant_id and _matches_all({"bills": b}, criteria)
            ]
            if "count(" in stmt_text.lower():
                return _ExecuteResult([len(rows)])
            rows.sort(key=lambda b: (b.closed_at, str(b.id)))
            return _ExecuteResult(rows)

        raise AssertionError(f"Unsupported table query: {table_name}")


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


def _auth_headers(
    settings: Any,
    *,
    tenant_id: UUID,
    role: UserRole,
    user_id: UUID | None = None,
) -> dict[str, str]:
    token = create_access_token(
        user_id=user_id or uuid4(),
        tenant_id=tenant_id,
        role=role,
        settings=settings,
    )
    return {"Authorization": f"Bearer {token}"}


def test_close_bill_scenario2_main_alt_flows_receipt_and_history() -> None:
    config_mod, main_mod = _load_billing_modules()
    settings = config_mod.BillingReportsServiceSettings(jwt_secret_key=JWT_SECRET)
    redis = InMemoryRedis(healthy=True)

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
        currency="TRY",
        tax_rate=Decimal("0.1000"),
    )
    table_5 = RestaurantTable(
        id=uuid4(),
        tenant_id=tenant_a.id,
        table_number=5,
        name="Table 5",
        capacity=4,
        status=TableStatus.OCCUPIED.value,
    )
    table_6_blocked = RestaurantTable(
        id=uuid4(),
        tenant_id=tenant_a.id,
        table_number=6,
        name="Table 6",
        capacity=4,
        status=TableStatus.AWAITING_ORDER.value,
    )
    table_7_empty = RestaurantTable(
        id=uuid4(),
        tenant_id=tenant_a.id,
        table_number=7,
        name="Table 7",
        capacity=2,
        status=TableStatus.EMPTY.value,
    )

    kebap_id, ayran_id = uuid4(), uuid4()
    now = datetime(2026, 12, 14, 15, 0, 0, tzinfo=UTC)

    o5_ready = Order(
        id=uuid4(),
        tenant_id=tenant_a.id,
        table_id=table_5.id,
        source=OrderSource.QR.value,
        status=OrderStatus.READY.value,
        subtotal=Decimal("360.00"),
        created_at=now,
    )
    o5_delivered = Order(
        id=uuid4(),
        tenant_id=tenant_a.id,
        table_id=table_5.id,
        source=OrderSource.WAITER.value,
        status=OrderStatus.DELIVERED.value,
        subtotal=Decimal("90.00"),
        created_at=now + timedelta(minutes=5),
    )
    o5_cancelled = Order(
        id=uuid4(),
        tenant_id=tenant_a.id,
        table_id=table_5.id,
        source=OrderSource.QR.value,
        status=OrderStatus.CANCELLED.value,
        subtotal=Decimal("180.00"),
        created_at=now + timedelta(minutes=2),
    )
    o6_preparing = Order(
        id=uuid4(),
        tenant_id=tenant_a.id,
        table_id=table_6_blocked.id,
        source=OrderSource.QR.value,
        status=OrderStatus.PREPARING.value,
        subtotal=Decimal("180.00"),
        created_at=now,
    )

    store = _FakeStore(
        tenants=[tenant_a, tenant_b],
        tables=[table_5, table_6_blocked, table_7_empty],
        orders=[o5_ready, o5_delivered, o5_cancelled, o6_preparing],
        order_items=[
            OrderItem(
                id=uuid4(),
                tenant_id=tenant_a.id,
                order_id=o5_ready.id,
                menu_item_id=kebap_id,
                item_name="Adana Kebap",
                quantity=2,
                unit_price=Decimal("180.00"),
                line_total=Decimal("360.00"),
                created_at=now,
            ),
            OrderItem(
                id=uuid4(),
                tenant_id=tenant_a.id,
                order_id=o5_delivered.id,
                menu_item_id=ayran_id,
                item_name="Ayran",
                quantity=3,
                unit_price=Decimal("30.00"),
                line_total=Decimal("90.00"),
                created_at=now + timedelta(minutes=5),
            ),
            OrderItem(
                id=uuid4(),
                tenant_id=tenant_a.id,
                order_id=o5_cancelled.id,
                menu_item_id=kebap_id,
                item_name="Adana Kebap",
                quantity=1,
                unit_price=Decimal("180.00"),
                line_total=Decimal("180.00"),
                created_at=now + timedelta(minutes=2),
            ),
            OrderItem(
                id=uuid4(),
                tenant_id=tenant_a.id,
                order_id=o6_preparing.id,
                menu_item_id=kebap_id,
                item_name="Adana Kebap",
                quantity=1,
                unit_price=Decimal("180.00"),
                line_total=Decimal("180.00"),
                created_at=now,
            ),
        ],
    )

    app = main_mod.create_app(
        settings,
        redis_client=redis,
        db_session_factory=lambda: _FakeAsyncSession(store),
    )

    cashier_id = uuid4()
    cashier_h = _auth_headers(
        settings,
        tenant_id=tenant_a.id,
        role=UserRole.CASHIER,
        user_id=cashier_id,
    )
    manager_h = _auth_headers(settings, tenant_id=tenant_a.id, role=UserRole.MANAGER)
    waiter_h = _auth_headers(settings, tenant_id=tenant_a.id, role=UserRole.WAITER)
    chef_h = _auth_headers(settings, tenant_id=tenant_a.id, role=UserRole.CHEF)
    tenant_b_cashier_h = _auth_headers(settings, tenant_id=tenant_b.id, role=UserRole.CASHIER)

    with TestClient(app) as client:
        # Ensure healthz is NOT shadowed by /{bill_id}
        assert client.get("/api/v1/bills/healthz").status_code == 200

        # Scenario 2 Alt Flow B: non-cashier roles receive 403 Forbidden
        for denied_h in (waiter_h, chef_h, manager_h):
            res = client.post(
                "/api/v1/bills/close",
                headers=denied_h,
                json={"table_id": str(table_5.id), "payment_method": "card"},
            )
            assert res.status_code == 403
            assert "cashier" in res.json()["detail"].lower()

        # Cross-tenant cashier receives 404 Not Found
        assert (
            client.post(
                "/api/v1/bills/close",
                headers=tenant_b_cashier_h,
                json={"table_id": str(table_5.id), "payment_method": "card"},
            ).status_code
            == 404
        )

        # Scenario 2 Alt Flow A: unready order returns 409 with blocking_orders & zero side effects
        blocked_res = client.post(
            "/api/v1/bills/close",
            headers=cashier_h,
            json={"table_id": str(table_6_blocked.id), "payment_method": "cash"},
        )
        assert blocked_res.status_code == 409
        blocked_body = blocked_res.json()
        assert "Ready or Delivered" in blocked_body["detail"]
        assert blocked_body["blocking_order_ids"] == [str(o6_preparing.id)]
        assert blocked_body["blocking_orders"][0]["status"] == "preparing"
        assert store.bills == []
        assert store.audit_logs == []
        assert redis.published == []

        # Empty table returns 409
        empty_res = client.post(
            "/api/v1/bills/close",
            headers=cashier_h,
            json={"table_id": str(table_7_empty.id), "payment_method": "cash"},
        )
        assert empty_res.status_code == 409
        assert "No open unpaid orders" in empty_res.json()["detail"]

        # Scenario 2 Main Flow: Table 5 closes cleanly -> 201 Created
        close_res = client.post(
            "/api/v1/bills/close",
            headers=cashier_h,
            json={"table_id": str(table_5.id), "payment_method": "card"},
        )
        assert close_res.status_code == 201, close_res.text
        receipt = close_res.json()
        assert receipt["tenant_id"] == str(tenant_a.id)
        assert receipt["table_id"] == str(table_5.id)
        assert receipt["table_number"] == 5
        assert receipt["table_name"] == "Table 5"
        assert receipt["cashier_user_id"] == str(cashier_id)
        assert receipt["payment_method"] == "card"
        assert receipt["subtotal"] == "450.00"
        assert receipt["tax_rate"] == "0.10"
        assert receipt["tax_amount"] == "45.00"
        assert receipt["grand_total"] == "495.00"
        assert receipt["currency"] == "TRY"
        assert set(receipt["closed_order_ids"]) == {str(o5_ready.id), str(o5_delivered.id)}
        assert str(o5_cancelled.id) not in receipt["closed_order_ids"]

        # Verify DB transitions, audit log, and Redis table_status_changed event
        assert table_5.status == TableStatus.EMPTY.value
        assert o5_ready.status == OrderStatus.PAID.value
        assert o5_delivered.status == OrderStatus.PAID.value
        assert o5_cancelled.status == OrderStatus.CANCELLED.value
        assert o5_cancelled.bill_id is None
        assert len(store.audit_logs) == 1
        assert store.audit_logs[0]["action"] == AuditAction.BILL_CLOSED.value
        assert store.audit_logs[0]["entity_id"] == receipt["bill_id"]

        assert len(redis.published) == 1
        channel, raw_event = redis.published[0]
        assert channel == tables_channel(tenant_a.id)
        event_data = json.loads(raw_event)
        assert event_data["event"] == "table_status_changed"
        assert event_data["table_id"] == str(table_5.id)
        assert event_data["status"] == TableStatus.EMPTY.value

        # Closing Table 5 a second time returns 409
        second_close = client.post(
            "/api/v1/bills/close",
            headers=cashier_h,
            json={"table_id": str(table_5.id), "payment_method": "card"},
        )
        assert second_close.status_code == 409

        # GET /api/v1/bills/{bill_id} returns exact identical receipt for cashier & manager
        for allowed_h in (cashier_h, manager_h):
            detail = client.get(f"/api/v1/bills/{receipt['bill_id']}", headers=allowed_h)
            assert detail.status_code == 200
            assert detail.json() == receipt
        bill_id_str = receipt["bill_id"]
        assert client.get(f"/api/v1/bills/{bill_id_str}", headers=waiter_h).status_code == 403
        assert (
            client.get(f"/api/v1/bills/{bill_id_str}", headers=tenant_b_cashier_h).status_code
            == 404
        )

        # GET /api/v1/bills/history returns closed bill & validates dates/RBAC
        bill_day = receipt["closed_at"][:10]
        hist_res = client.get(
            f"/api/v1/bills/history?from={bill_day}&to={bill_day}&limit=10&offset=0",
            headers=cashier_h,
        )
        assert hist_res.status_code == 200
        assert hist_res.json()["total"] == 1
        assert hist_res.json()["items"][0]["bill_id"] == bill_id_str
        assert client.get("/api/v1/bills/history", headers=waiter_h).status_code == 403
        bad_hist = client.get(
            "/api/v1/bills/history?from=2026-12-20&to=2026-12-10",
            headers=cashier_h,
        )
        assert bad_hist.status_code == 400


def test_revenue_report_endpoint_rbac_validation_zero_fill_and_isolation() -> None:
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
        tax_rate=Decimal("0.1000"),
    )
    table_a = RestaurantTable(
        id=uuid4(),
        tenant_id=tenant_a.id,
        table_number=1,
        name="Table 1",
        capacity=4,
        status=TableStatus.EMPTY.value,
    )
    kebap_id, ayran_id = uuid4(), uuid4()
    b1_id, b2_id, b_other_id = uuid4(), uuid4(), uuid4()
    o1_id, o2_id, o_unpaid_id = uuid4(), uuid4(), uuid4()

    d1 = datetime(2026, 12, 12, 13, 0, 0, tzinfo=UTC)
    d3 = datetime(2026, 12, 14, 18, 30, 0, tzinfo=UTC)

    store = _FakeStore(
        tenants=[tenant_a, tenant_b],
        tables=[table_a],
        bills=[
            Bill(
                id=b1_id,
                tenant_id=tenant_a.id,
                table_id=table_a.id,
                cashier_user_id=uuid4(),
                payment_method=PaymentMethod.CASH.value,
                subtotal=Decimal("200.00"),
                tax_rate=Decimal("0.1000"),
                tax_amount=Decimal("20.00"),
                grand_total=Decimal("220.00"),
                currency="TRY",
                closed_at=d1,
            ),
            Bill(
                id=b2_id,
                tenant_id=tenant_a.id,
                table_id=table_a.id,
                cashier_user_id=uuid4(),
                payment_method=PaymentMethod.CARD.value,
                subtotal=Decimal("450.00"),
                tax_rate=Decimal("0.1000"),
                tax_amount=Decimal("45.00"),
                grand_total=Decimal("495.00"),
                currency="TRY",
                closed_at=d3,
            ),
            # Tenant B bill -> must not leak
            Bill(
                id=b_other_id,
                tenant_id=tenant_b.id,
                table_id=uuid4(),
                cashier_user_id=uuid4(),
                payment_method=PaymentMethod.CARD.value,
                subtotal=Decimal("999.00"),
                tax_rate=Decimal("0.1000"),
                tax_amount=Decimal("99.90"),
                grand_total=Decimal("1098.90"),
                currency="EUR",
                closed_at=d3,
            ),
        ],
        orders=[
            Order(
                id=o1_id,
                tenant_id=tenant_a.id,
                table_id=table_a.id,
                bill_id=b1_id,
                source=OrderSource.WAITER.value,
                status=OrderStatus.PAID.value,
                subtotal=Decimal("200.00"),
                created_at=d1,
            ),
            Order(
                id=o2_id,
                tenant_id=tenant_a.id,
                table_id=table_a.id,
                bill_id=b2_id,
                source=OrderSource.QR.value,
                status=OrderStatus.PAID.value,
                subtotal=Decimal("450.00"),
                created_at=d3,
            ),
            # Unpaid order -> must not appear in top_items
            Order(
                id=o_unpaid_id,
                tenant_id=tenant_a.id,
                table_id=table_a.id,
                bill_id=None,
                source=OrderSource.WAITER.value,
                status=OrderStatus.READY.value,
                subtotal=Decimal("900.00"),
                created_at=d3,
            ),
        ],
        order_items=[
            OrderItem(
                id=uuid4(),
                tenant_id=tenant_a.id,
                order_id=o1_id,
                menu_item_id=kebap_id,
                item_name="Adana Kebap",
                quantity=1,
                unit_price=Decimal("200.00"),
                line_total=Decimal("200.00"),
                created_at=d1,
            ),
            OrderItem(
                id=uuid4(),
                tenant_id=tenant_a.id,
                order_id=o2_id,
                menu_item_id=kebap_id,
                item_name="Adana Kebap",
                quantity=2,
                unit_price=Decimal("180.00"),
                line_total=Decimal("360.00"),
                created_at=d3,
            ),
            OrderItem(
                id=uuid4(),
                tenant_id=tenant_a.id,
                order_id=o2_id,
                menu_item_id=ayran_id,
                item_name="Ayran",
                quantity=3,
                unit_price=Decimal("30.00"),
                line_total=Decimal("90.00"),
                created_at=d3,
            ),
            OrderItem(
                id=uuid4(),
                tenant_id=tenant_a.id,
                order_id=o_unpaid_id,
                menu_item_id=ayran_id,
                item_name="Ayran",
                quantity=30,
                unit_price=Decimal("30.00"),
                line_total=Decimal("900.00"),
                created_at=d3,
            ),
        ],
    )

    app = main_mod.create_app(
        settings,
        redis_client=InMemoryRedis(healthy=True),
        db_session_factory=lambda: _FakeAsyncSession(store),
    )

    mgr_h = _auth_headers(settings, tenant_id=tenant_a.id, role=UserRole.MANAGER)
    with TestClient(app) as client:
        # Manager-only RBAC
        for denied_role in (UserRole.WAITER, UserRole.CHEF, UserRole.CASHIER):
            h = _auth_headers(settings, tenant_id=tenant_a.id, role=denied_role)
            assert (
                client.get(
                    "/api/v1/reports/revenue?from=2026-12-12&to=2026-12-14",
                    headers=h,
                ).status_code
                == 403
            )

        # Invalid dates -> 400 Bad Request
        assert (
            client.get(
                "/api/v1/reports/revenue?from=2026-12-15&to=2026-12-10",
                headers=mgr_h,
            ).status_code
            == 400
        )
        assert (
            client.get(
                "/api/v1/reports/revenue?from=bad-date&to=2026-12-14",
                headers=mgr_h,
            ).status_code
            == 400
        )

        res = client.get(
            "/api/v1/reports/revenue?from=2026-12-12&to=2026-12-14",
            headers=mgr_h,
        )
        assert res.status_code == 200, res.text
        data = res.json()
        assert data["from"] == "2026-12-12"
        assert data["to"] == "2026-12-14"
        assert data["currency"] == "TRY"
        assert data["summary"] == {
            "total_revenue": "715.00",
            "total_subtotal": "650.00",
            "total_tax": "65.00",
            "closed_bill_count": 2,
            "average_bill_value": "357.50",
            "payment_breakdown": {"cash": "220.00", "card": "495.00"},
        }
        assert data["daily_series"] == [
            {"date": "2026-12-12", "revenue": "220.00", "bill_count": 1},
            {"date": "2026-12-13", "revenue": "0.00", "bill_count": 0},
            {"date": "2026-12-14", "revenue": "495.00", "bill_count": 1},
        ]
        # Adana Kebap (qty 3, rev 560.00) beats Ayran (qty 3, rev 90.00); unpaid order excluded
        assert data["top_items"] == [
            {
                "menu_item_id": str(kebap_id),
                "name": "Adana Kebap",
                "quantity_sold": 3,
                "total_revenue": "560.00",
            },
            {
                "menu_item_id": str(ayran_id),
                "name": "Ayran",
                "quantity_sold": 3,
                "total_revenue": "90.00",
            },
        ]
