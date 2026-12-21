"""Day 19 unit tests for Cashier billing edge cases (FR-2, US-4, Scenario 2).

Covers:
1. Multiple orders (Waiter + Customer QR + mid-service price change + excluded cancelled & paid)
   merged accurately onto a single table check with exact Decimal/ROUND_HALF_UP math.
2. Partial ready orders blocking close (delivered + ready + preparing + pending + cancelled):
   verifies 409 Conflict lists ONLY unready orders, causes zero partial DB mutation, updates
   as orders become ready, and unblocks immediately when the remaining pending order is cancelled.
3. Closed bill history list (`GET /api/v1/bills/history`) & printable receipt (`GET /bills/{id}`):
   consecutive seatings on the same table, reverse-chronological sorting, `limit`/`offset`
   pagination, UTC `from`/`to` date filtering & 400 validation, `Cache-Control: no-store`,
   RBAC, and cross-tenant isolation.
"""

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
from shared.security import create_access_token

ROOT_DIR = Path(__file__).resolve().parents[2]
BILLING_DIR = ROOT_DIR / "services" / "billing-reports-service"
JWT_SECRET = "unit-test-day19-cashier-edge-32b"


class _StubRedis:
    def __init__(self) -> None:
        self.published: list[tuple[str, str]] = []

    async def ping(self) -> bool:
        return True

    async def exists(self, key: str) -> int:
        del key
        return 0

    async def publish(self, channel: str, message: str) -> int:
        self.published.append((channel, message))
        return 1

    async def aclose(self) -> None:
        return None


@dataclass
class _FakeStore:
    tenants: list[Tenant] = field(default_factory=list)
    tables: list[RestaurantTable] = field(default_factory=list)
    orders: list[Order] = field(default_factory=list)
    order_items: list[OrderItem] = field(default_factory=list)
    bills: list[Bill] = field(default_factory=list)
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
            if op_name == "ge" and (val is None or val < right):
                return False
            if op_name == "lt" and (val is None or val >= right):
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
            matched_bills = [
                b
                for b in self.store.bills
                if b.tenant_id == self.active_tenant_id and _matches_criteria(b, criteria)
            ]
            if "count(" in stmt_text.lower():
                return _ExecuteResult([len(matched_bills)])

            table_map = {t.id: t for t in self.store.tables}
            matched_bills.sort(key=lambda b: (b.closed_at, str(b.id)), reverse=True)

            # Respect SQLAlchemy .limit() / .offset() clauses on history queries
            offset = int(getattr(statement._offset_clause, "value", 0) or 0)
            limit = getattr(statement._limit_clause, "value", None)
            sliced = matched_bills[offset : offset + int(limit)] if limit is not None else (
                matched_bills[offset:]
            )

            if len(statement.column_descriptions) == 3:
                return _ExecuteResult(
                    [
                        (b, table_map[b.table_id].table_number, table_map[b.table_id].name)
                        for b in sliced
                    ]
                )
            return _ExecuteResult([(b, table_map[b.table_id]) for b in sliced])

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


def test_day19_edge_multiple_orders_merged_with_price_change_and_partial_ready_blocking() -> None:
    """Verify multi-order merging (Waiter + QR + price update) & partial ready Alt Flow A."""
    config_mod, main_mod = _load_billing_modules()
    settings = config_mod.BillingReportsServiceSettings(jwt_secret_key=JWT_SECRET)
    stub_redis = _StubRedis()

    tenant_id = uuid4()
    table_id = uuid4()
    waiter_id = uuid4()
    prior_bill_id = uuid4()
    item_kebap = uuid4()
    item_ayran = uuid4()
    item_kunefe = uuid4()
    t0 = datetime(2026, 12, 21, 14, 0, 0, tzinfo=UTC)

    table = RestaurantTable(
        id=table_id,
        tenant_id=tenant_id,
        table_number=7,
        name="Terrace 7",
        capacity=6,
        status=TableStatus.AWAITING_ORDER.value,
        qr_version=1,
        created_at=t0,
        updated_at=t0,
    )

    # Prior seating's paid order (must be excluded from current open check)
    paid_order_id = uuid4()
    # Current seating:
    #   order_1: Waiter, delivered (2x Adana @ 240.00 + 1x Ayran @ 45.00)
    #   order_2: QR, ready (3x Adana @ 240.00 -> merges with order_1 to 5x @ 240.00!)
    #   order_3: Waiter, preparing (1x Adana @ 260.05 mid-service price change -> separate line!)
    #   order_4: QR, pending (1x Kunefe @ 175.00 -> blocks close until cancelled)
    #   order_5: Waiter, cancelled (10x Ayran @ 45.00 -> excluded & never blocks)
    order_1_id, order_2_id, order_3_id, order_4_id, order_5_id = (
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
    )
    order_3 = Order(
        id=order_3_id,
        tenant_id=tenant_id,
        table_id=table_id,
        created_by_user_id=waiter_id,
        source=OrderSource.WAITER.value,
        status=OrderStatus.PREPARING.value,
        bill_id=None,
        created_at=t0 + timedelta(minutes=6),
        updated_at=t0 + timedelta(minutes=6),
    )
    order_4 = Order(
        id=order_4_id,
        tenant_id=tenant_id,
        table_id=table_id,
        created_by_user_id=None,
        source=OrderSource.QR.value,
        status=OrderStatus.PENDING.value,
        bill_id=None,
        created_at=t0 + timedelta(minutes=8),
        updated_at=t0 + timedelta(minutes=8),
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
        ],
        tables=[table],
        orders=[
            Order(
                id=paid_order_id,
                tenant_id=tenant_id,
                table_id=table_id,
                created_by_user_id=waiter_id,
                source=OrderSource.WAITER.value,
                status=OrderStatus.PAID.value,
                bill_id=prior_bill_id,
                created_at=t0 - timedelta(hours=2),
                updated_at=t0 - timedelta(hours=1),
            ),
            Order(
                id=order_1_id,
                tenant_id=tenant_id,
                table_id=table_id,
                created_by_user_id=waiter_id,
                source=OrderSource.WAITER.value,
                status=OrderStatus.DELIVERED.value,
                bill_id=None,
                created_at=t0 + timedelta(minutes=1),
                updated_at=t0 + timedelta(minutes=2),
            ),
            Order(
                id=order_2_id,
                tenant_id=tenant_id,
                table_id=table_id,
                created_by_user_id=None,
                source=OrderSource.QR.value,
                status=OrderStatus.READY.value,
                bill_id=None,
                created_at=t0 + timedelta(minutes=4),
                updated_at=t0 + timedelta(minutes=5),
            ),
            order_3,
            order_4,
            Order(
                id=order_5_id,
                tenant_id=tenant_id,
                table_id=table_id,
                created_by_user_id=waiter_id,
                source=OrderSource.WAITER.value,
                status=OrderStatus.CANCELLED.value,
                bill_id=None,
                created_at=t0 + timedelta(minutes=9),
                updated_at=t0 + timedelta(minutes=9),
            ),
        ],
        order_items=[
            OrderItem(
                id=uuid4(),
                tenant_id=tenant_id,
                order_id=paid_order_id,
                menu_item_id=item_kebap,
                item_name="Adana Kebap",
                quantity=4,
                unit_price=Decimal("240.00"),
                line_total=Decimal("960.00"),
                created_at=t0 - timedelta(hours=2),
            ),
            OrderItem(
                id=uuid4(),
                tenant_id=tenant_id,
                order_id=order_1_id,
                menu_item_id=item_kebap,
                item_name="Adana Kebap",
                quantity=2,
                unit_price=Decimal("240.00"),
                line_total=Decimal("480.00"),
                created_at=t0 + timedelta(minutes=1),
            ),
            OrderItem(
                id=uuid4(),
                tenant_id=tenant_id,
                order_id=order_1_id,
                menu_item_id=item_ayran,
                item_name="Ayran",
                quantity=1,
                unit_price=Decimal("45.00"),
                line_total=Decimal("45.00"),
                created_at=t0 + timedelta(minutes=1),
            ),
            OrderItem(
                id=uuid4(),
                tenant_id=tenant_id,
                order_id=order_2_id,
                menu_item_id=item_kebap,
                item_name="Adana Kebap",
                quantity=3,
                unit_price=Decimal("240.00"),
                line_total=Decimal("720.00"),
                created_at=t0 + timedelta(minutes=4),
            ),
            OrderItem(
                id=uuid4(),
                tenant_id=tenant_id,
                order_id=order_3_id,
                menu_item_id=item_kebap,
                item_name="Adana Kebap",
                quantity=1,
                unit_price=Decimal("260.05"),
                line_total=Decimal("260.05"),
                created_at=t0 + timedelta(minutes=6),
            ),
            OrderItem(
                id=uuid4(),
                tenant_id=tenant_id,
                order_id=order_4_id,
                menu_item_id=item_kunefe,
                item_name="Kunefe",
                quantity=1,
                unit_price=Decimal("175.00"),
                line_total=Decimal("175.00"),
                created_at=t0 + timedelta(minutes=8),
            ),
            OrderItem(
                id=uuid4(),
                tenant_id=tenant_id,
                order_id=order_5_id,
                menu_item_id=item_ayran,
                item_name="Ayran",
                quantity=10,
                unit_price=Decimal("45.00"),
                line_total=Decimal("450.00"),
                created_at=t0 + timedelta(minutes=9),
            ),
        ],
    )

    app = main_mod.create_app(
        settings,
        redis_client=stub_redis,
        db_session_factory=lambda: _FakeAsyncSession(store),
    )
    cashier_headers = _auth_header(settings, tenant_id=tenant_id, role=UserRole.CASHIER)

    with TestClient(app) as client:
        # 1. Partial ready preview: 4 open (2 ready/delivered + 2 unready); cancelled & paid omitted
        # Subtotal = 1200.00 (5x240) + 260.05 (1x260.05) + 45.00 + 175.00 = 1680.05
        # 10% tax = 168.005 -> ROUND_HALF_UP = 168.01, Grand Total = 1848.06
        preview = client.get(f"/api/v1/bills/table/{table_id}", headers=cashier_headers)
        assert preview.status_code == 200
        body = preview.json()
        assert body["can_close"] is False
        assert body["subtotal"] == "1680.05"
        assert body["tax_amount"] == "168.01"
        assert body["grand_total"] == "1848.06"
        assert [b["order_id"] for b in body["blocking_orders"]] == [
            str(order_3_id),
            str(order_4_id),
        ]
        assert [b["status"] for b in body["blocking_orders"]] == ["preparing", "pending"]

        # Verify Adana Kebap splits into 2 distinct unit_price lines (5x 240.00 + 1x 260.05)
        adana_lines = [row for row in body["items"] if row["name"] == "Adana Kebap"]
        assert [(row["quantity"], row["unit_price"], row["line_total"]) for row in adana_lines] == [
            (5, "240.00", "1200.00"),
            (1, "260.05", "260.05"),
        ]

        # 2. Close Bill blocked (409) with BOTH preparing & pending blockers, zero DB mutation
        blocked_1 = client.post(
            "/api/v1/bills/close",
            headers=cashier_headers,
            json={"table_id": str(table_id), "payment_method": "cash"},
        )
        assert blocked_1.status_code == 409
        err_1 = blocked_1.json()
        assert err_1["blocking_order_ids"] == [str(order_3_id), str(order_4_id)]
        assert len(store.bills) == 0
        assert table.status == TableStatus.AWAITING_ORDER.value
        assert stub_redis.published == []

        # 3. Order #3 becomes Ready -> still blocked by Order #4 (pending) alone!
        order_3.status = OrderStatus.READY.value
        blocked_2 = client.post(
            "/api/v1/bills/close",
            headers=cashier_headers,
            json={"table_id": str(table_id), "payment_method": "cash"},
        )
        assert blocked_2.status_code == 409
        assert blocked_2.json()["blocking_order_ids"] == [str(order_4_id)]
        assert len(store.bills) == 0

        # 4. Waiter cancels Order #4 (late dessert) -> immediately unblocks & recalculates totals
        # New subtotal = 1200.00 + 260.05 + 45.00 = 1505.05
        # 10% tax = 150.505 -> ROUND_HALF_UP = 150.51, Grand Total = 1655.56
        order_4.status = OrderStatus.CANCELLED.value
        ready_preview = client.get(f"/api/v1/bills/table/{table_id}", headers=cashier_headers)
        assert ready_preview.status_code == 200
        assert ready_preview.json()["can_close"] is True
        assert ready_preview.json()["blocking_orders"] == []
        assert ready_preview.json()["grand_total"] == "1655.56"

        closed = client.post(
            "/api/v1/bills/close",
            headers=cashier_headers,
            json={"table_id": str(table_id), "payment_method": "cash"},
        )
        assert closed.status_code == 201
        receipt = closed.json()
        assert receipt["payment_method"] == "cash"
        assert receipt["subtotal"] == "1505.05"
        assert receipt["tax_amount"] == "150.51"
        assert receipt["grand_total"] == "1655.56"
        assert receipt["closed_order_ids"] == [str(order_1_id), str(order_2_id), str(order_3_id)]
        assert table.status == TableStatus.EMPTY.value
        assert len(stub_redis.published) == 1

        # 5. Printable receipt detail (`GET /api/v1/bills/{bill_id}`) matches & emits no-store
        detail = client.get(f"/api/v1/bills/{receipt['bill_id']}", headers=cashier_headers)
        assert detail.status_code == 200
        assert detail.headers.get("cache-control") == "no-store"
        assert detail.json() == receipt


def test_day19_edge_closed_bill_history_pagination_date_filters_rbac_and_isolation() -> None:
    """Verify closed bill history ordering, limit/offset pagination, UTC date filters & RBAC."""
    config_mod, main_mod = _load_billing_modules()
    settings = config_mod.BillingReportsServiceSettings(jwt_secret_key=JWT_SECRET)

    tenant_a = uuid4()
    tenant_b = uuid4()
    table_a1 = uuid4()
    table_a2 = uuid4()
    table_b1 = uuid4()
    cashier_a = uuid4()
    cashier_b = uuid4()

    day_1 = datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC)
    day_2_first = datetime(2026, 12, 20, 13, 0, 0, tzinfo=UTC)
    day_2_second = datetime(2026, 12, 20, 19, 30, 0, tzinfo=UTC)

    bill_1_id, bill_2_id, bill_3_id, bill_b_id = uuid4(), uuid4(), uuid4(), uuid4()
    store = _FakeStore(
        tenants=[
            Tenant(
                id=tenant_a,
                name="Bistro Istanbul",
                slug="bistro-istanbul",
                tax_rate=Decimal("0.10"),
                currency="TRY",
                is_active=True,
                created_at=day_1,
                updated_at=day_1,
            ),
            Tenant(
                id=tenant_b,
                name="Aegean Kitchen",
                slug="aegean-kitchen",
                tax_rate=Decimal("0.10"),
                currency="TRY",
                is_active=True,
                created_at=day_1,
                updated_at=day_1,
            ),
        ],
        tables=[
            RestaurantTable(
                id=table_a1,
                tenant_id=tenant_a,
                table_number=1,
                name="Table 1",
                capacity=4,
                status=TableStatus.EMPTY.value,
                qr_version=1,
                created_at=day_1,
                updated_at=day_1,
            ),
            RestaurantTable(
                id=table_a2,
                tenant_id=tenant_a,
                table_number=2,
                name="Table 2",
                capacity=4,
                status=TableStatus.EMPTY.value,
                qr_version=1,
                created_at=day_1,
                updated_at=day_1,
            ),
            RestaurantTable(
                id=table_b1,
                tenant_id=tenant_b,
                table_number=1,
                name="Aegean 1",
                capacity=4,
                status=TableStatus.EMPTY.value,
                qr_version=1,
                created_at=day_1,
                updated_at=day_1,
            ),
        ],
        bills=[
            Bill(
                id=bill_1_id,
                tenant_id=tenant_a,
                table_id=table_a1,
                cashier_user_id=cashier_a,
                payment_method=PaymentMethod.CASH.value,
                subtotal=Decimal("200.00"),
                tax_rate=Decimal("0.10"),
                tax_amount=Decimal("20.00"),
                grand_total=Decimal("220.00"),
                currency="TRY",
                closed_at=day_1,
            ),
            Bill(
                id=bill_2_id,
                tenant_id=tenant_a,
                table_id=table_a1,  # Consecutive seating on the same Table 1
                cashier_user_id=cashier_a,
                payment_method=PaymentMethod.CARD.value,
                subtotal=Decimal("300.00"),
                tax_rate=Decimal("0.10"),
                tax_amount=Decimal("30.00"),
                grand_total=Decimal("330.00"),
                currency="TRY",
                closed_at=day_2_first,
            ),
            Bill(
                id=bill_3_id,
                tenant_id=tenant_a,
                table_id=table_a2,
                cashier_user_id=cashier_a,
                payment_method=PaymentMethod.CASH.value,
                subtotal=Decimal("500.00"),
                tax_rate=Decimal("0.10"),
                tax_amount=Decimal("50.00"),
                grand_total=Decimal("550.00"),
                currency="TRY",
                closed_at=day_2_second,
            ),
            Bill(
                id=bill_b_id,
                tenant_id=tenant_b,
                table_id=table_b1,
                cashier_user_id=cashier_b,
                payment_method=PaymentMethod.CARD.value,
                subtotal=Decimal("999.00"),
                tax_rate=Decimal("0.10"),
                tax_amount=Decimal("99.90"),
                grand_total=Decimal("1098.90"),
                currency="TRY",
                closed_at=day_2_second,
            ),
        ],
    )

    app = main_mod.create_app(
        settings,
        redis_client=_StubRedis(),
        db_session_factory=lambda: _FakeAsyncSession(store),
    )
    cashier_a_hdr = _auth_header(settings, tenant_id=tenant_a, role=UserRole.CASHIER)
    manager_a_hdr = _auth_header(settings, tenant_id=tenant_a, role=UserRole.MANAGER)
    waiter_a_hdr = _auth_header(settings, tenant_id=tenant_a, role=UserRole.WAITER)
    chef_a_hdr = _auth_header(settings, tenant_id=tenant_a, role=UserRole.CHEF)
    cashier_b_hdr = _auth_header(settings, tenant_id=tenant_b, role=UserRole.CASHIER)

    with TestClient(app) as client:
        # 1. Full history reverse-chronological (bill_3 -> bill_2 -> bill_1), Tenant B hidden
        full = client.get("/api/v1/bills/history", headers=cashier_a_hdr)
        assert full.status_code == 200
        assert full.headers.get("cache-control") == "no-store"
        assert full.json()["total"] == 3
        assert [row["bill_id"] for row in full.json()["items"]] == [
            str(bill_3_id),
            str(bill_2_id),
            str(bill_1_id),
        ]

        # 2. Pagination (limit/offset) preserves total & slices cleanly without duplicates
        page_0 = client.get("/api/v1/bills/history?limit=1&offset=0", headers=cashier_a_hdr).json()
        page_1 = client.get("/api/v1/bills/history?limit=1&offset=1", headers=cashier_a_hdr).json()
        page_2 = client.get("/api/v1/bills/history?limit=1&offset=2", headers=cashier_a_hdr).json()
        page_oob = client.get(
            "/api/v1/bills/history?limit=1&offset=10", headers=cashier_a_hdr
        ).json()
        assert page_0["total"] == page_1["total"] == page_2["total"] == page_oob["total"] == 3
        assert [
            page_0["items"][0]["bill_id"],
            page_1["items"][0]["bill_id"],
            page_2["items"][0]["bill_id"],
        ] == [
            str(bill_3_id),
            str(bill_2_id),
            str(bill_1_id),
        ]
        assert page_oob["items"] == []

        # 3. UTC date filters (`from`/`to`) + 400 validation
        day_2_only = client.get(
            "/api/v1/bills/history?from=2026-12-20&to=2026-12-20", headers=manager_a_hdr
        )
        assert day_2_only.status_code == 200
        assert day_2_only.json()["total"] == 2
        assert [row["bill_id"] for row in day_2_only.json()["items"]] == [
            str(bill_3_id),
            str(bill_2_id),
        ]

        empty_range = client.get(
            "/api/v1/bills/history?from=2026-12-01&to=2026-12-02", headers=cashier_a_hdr
        )
        assert empty_range.status_code == 200
        assert empty_range.json() == {"total": 0, "items": []}

        assert (
            client.get(
                "/api/v1/bills/history?from=2026-12-21&to=2026-12-19", headers=cashier_a_hdr
            ).status_code
            == 400
        )
        assert (
            client.get("/api/v1/bills/history?from=not-a-date", headers=cashier_a_hdr).status_code
            == 400
        )

        # 4. RBAC & cross-tenant isolation
        assert client.get("/api/v1/bills/history", headers=waiter_a_hdr).status_code == 403
        assert client.get("/api/v1/bills/history", headers=chef_a_hdr).status_code == 403
        assert client.get(f"/api/v1/bills/{bill_1_id}", headers=waiter_a_hdr).status_code == 403
        assert client.get(f"/api/v1/bills/{bill_1_id}", headers=cashier_b_hdr).status_code == 404

        b_hist = client.get("/api/v1/bills/history", headers=cashier_b_hdr).json()
        assert b_hist["total"] == 1
        assert b_hist["items"][0]["bill_id"] == str(bill_b_id)
