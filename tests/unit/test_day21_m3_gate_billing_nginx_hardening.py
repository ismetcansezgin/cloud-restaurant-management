"""Day 21 M3 Gate unit tests: billing-reports-service & Nginx single-origin hardening.

Verifies `@aydin-eng`'s Milestone 3 Gate edge-case fixes:
1. `POST /api/v1/bills/close` emits `Cache-Control: no-store` on all outcomes
   (`409` zero open orders, `409` unready blocking orders, and `201` closed bill),
   completing 100% `no-store` coverage across every `billing-reports-service` route.
2. `close_table_bill` sets `.execution_options(populate_existing=True)` on both
   `FOR UPDATE` locked queries (`RestaurantTable` and `Order`) so concurrent close
   transactions never read stale ORM identity-map attributes.
3. All 5 Nginx TLS 1.3 upstream proxy blocks (`/api/v1/auth`, `menu|tables|audit-logs`,
   `orders|qr`, `bills|reports`, and `/ws`) set `proxy_buffering off;` while preserving
   HSTS/security headers, JSON 404 `/api/` guard, and `no-store` SPA index fallback.
"""

from __future__ import annotations

import importlib
import re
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
from sqlalchemy.sql.selectable import Join, Select
from tests.conftest import InMemoryRedis

from shared.models import (
    Bill,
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
NGINX_CONF = ROOT_DIR / "infra" / "nginx" / "nginx.conf"
STATIC_MODE_CONF = ROOT_DIR / "infra" / "nginx" / "frontend-modes" / "frontend-static.conf"
JWT_SECRET = "unit-test-day21-m3-gate-secret-32"


@dataclass
class _FakeStore:
    tenants: list[Tenant] = field(default_factory=list)
    tables: list[RestaurantTable] = field(default_factory=list)
    orders: list[Order] = field(default_factory=list)
    order_items: list[OrderItem] = field(default_factory=list)
    bills: list[Bill] = field(default_factory=list)
    audit_logs: list[dict[str, Any]] = field(default_factory=list)
    for_update_populate_existing: list[tuple[str, bool]] = field(default_factory=list)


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
    val = getattr(obj, clause.left.name)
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
    """In-memory AsyncSession capturing `FOR UPDATE` + `populate_existing` execution options."""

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
        if isinstance(obj, Bill):
            self.store.bills.append(obj)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        return None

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

        if getattr(statement, "_for_update_arg", None) is not None and not isinstance(
            first_from, Join
        ):
            exec_opts = statement.get_execution_options()
            self.store.for_update_populate_existing.append(
                (first_from.name, bool(exec_opts.get("populate_existing", False)))
            )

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
                    if tbl is not None and _matches_all({"bills": bill, "tables": tbl}, criteria):
                        joined.append((bill, tbl))
                joined.sort(key=lambda pair: (pair[0].closed_at, str(pair[0].id)), reverse=True)
                if len(statement.column_descriptions) == 3:
                    return _ExecuteResult([(b, t.table_number, t.name) for b, t in joined])
                return _ExecuteResult(joined)
            if left_name == "order_items" and right_name == "orders":
                order_map = {
                    o.id: o for o in self.store.orders if o.tenant_id == self.active_tenant_id
                }
                matched: list[OrderItem] = []
                for item in self.store.order_items:
                    if item.tenant_id != self.active_tenant_id:
                        continue
                    order = order_map.get(item.order_id)
                    if order is not None and _matches_all(
                        {"order_items": item, "orders": order}, criteria
                    ):
                        matched.append(item)
                return _ExecuteResult(matched)
            raise AssertionError(f"Unhandled join: {left_name} JOIN {right_name}")

        tname = first_from.name
        if tname == "tenants":
            rows = [t for t in self.store.tenants if _matches_all({"tenants": t}, criteria)]
            if len(statement.column_descriptions) == 2:
                return _ExecuteResult([(t.tax_rate, t.currency) for t in rows])
            return _ExecuteResult(rows)
        if tname == "tables":
            return _ExecuteResult(
                [
                    t
                    for t in self.store.tables
                    if t.tenant_id == self.active_tenant_id
                    and _matches_all({"tables": t}, criteria)
                ]
            )
        if tname == "orders":
            return _ExecuteResult(
                [
                    o
                    for o in self.store.orders
                    if o.tenant_id == self.active_tenant_id
                    and _matches_all({"orders": o}, criteria)
                ]
            )
        if tname == "order_items":
            return _ExecuteResult(
                [
                    i
                    for i in self.store.order_items
                    if i.tenant_id == self.active_tenant_id
                    and _matches_all({"order_items": i}, criteria)
                ]
            )
        if tname == "bills":
            rows = [
                b
                for b in self.store.bills
                if b.tenant_id == self.active_tenant_id and _matches_all({"bills": b}, criteria)
            ]
            if "count(" in stmt_text.lower():
                return _ExecuteResult([len(rows)])
            return _ExecuteResult(rows)
        raise AssertionError(f"Unhandled table: {tname}")


def _load_billing_app() -> tuple[ModuleType, ModuleType]:
    if str(BILLING_DIR) not in sys.path:
        sys.path.insert(0, str(BILLING_DIR))
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            del sys.modules[name]
    return importlib.import_module("app.config"), importlib.import_module("app.main")


def _extract_location_block(conf_text: str, location_header: str) -> str:
    pattern = re.compile(re.escape(location_header) + r"\s*\{(?P<body>[^}]*)\}", re.MULTILINE)
    match = pattern.search(conf_text)
    assert match is not None, f"Could not find Nginx block {location_header!r}"
    return match.group("body")


def test_day21_m3_gate_billing_close_emits_no_store_and_populate_existing_locks() -> None:
    tenant_id = uuid4()
    cashier_id = uuid4()
    manager_id = uuid4()
    table_id = uuid4()
    menu_item_id = uuid4()
    now = datetime(2026, 12, 23, 18, 0, 0, tzinfo=UTC)

    store = _FakeStore(
        tenants=[
            Tenant(
                id=tenant_id,
                slug="bistro-m3",
                name="Bistro M3",
                currency="TRY",
                tax_rate=Decimal("0.1000"),
                is_active=True,
            )
        ],
        tables=[
            RestaurantTable(
                id=table_id,
                tenant_id=tenant_id,
                table_number=7,
                name="Table 7",
                capacity=4,
                status=TableStatus.EMPTY.value,
                qr_version=1,
                updated_at=now,
            )
        ],
    )

    cfg_mod, main_mod = _load_billing_app()
    settings = cfg_mod.BillingReportsServiceSettings(jwt_secret_key=JWT_SECRET)
    app = main_mod.create_app(
        settings=settings,
        redis_client=InMemoryRedis(),
        db_session_factory=lambda: _FakeAsyncSession(store),
    )

    cashier_tok = create_access_token(
        user_id=cashier_id,
        tenant_id=tenant_id,
        role=UserRole.CASHIER,
        settings=settings,
    )
    manager_tok = create_access_token(
        user_id=manager_id,
        tenant_id=tenant_id,
        role=UserRole.MANAGER,
        settings=settings,
    )
    cashier_hdr = {"Authorization": f"Bearer {cashier_tok}"}
    manager_hdr = {"Authorization": f"Bearer {manager_tok}"}

    with TestClient(app) as client:
        # 1. Close on empty table -> 409 Conflict with Cache-Control: no-store
        empty_close = client.post(
            "/api/v1/bills/close",
            headers=cashier_hdr,
            json={"table_id": str(table_id), "payment_method": "cash"},
        )
        assert empty_close.status_code == 409
        assert empty_close.headers.get("cache-control") == "no-store"

        # Verify both FOR UPDATE queries requested populate_existing=True
        assert ("tables", True) in store.for_update_populate_existing
        assert ("orders", True) in store.for_update_populate_existing

        # 2. Add pending order -> 409 unready blocking response with Cache-Control: no-store
        order_id = uuid4()
        order = Order(
            id=order_id,
            tenant_id=tenant_id,
            table_id=table_id,
            bill_id=None,
            created_by_user_id=None,
            source=OrderSource.QR.value,
            status=OrderStatus.PENDING.value,
            subtotal=Decimal("200.00"),
            created_at=now,
            updated_at=now,
        )
        store.orders.append(order)
        store.order_items.append(
            OrderItem(
                id=uuid4(),
                tenant_id=tenant_id,
                order_id=order_id,
                menu_item_id=menu_item_id,
                item_name="Adana Kebap",
                quantity=1,
                unit_price=Decimal("200.00"),
                line_total=Decimal("200.00"),
                notes=None,
                created_at=now,
            )
        )
        store.tables[0].status = TableStatus.AWAITING_ORDER.value

        blocked_close = client.post(
            "/api/v1/bills/close",
            headers=cashier_hdr,
            json={"table_id": str(table_id), "payment_method": "card"},
        )
        assert blocked_close.status_code == 409
        assert blocked_close.headers.get("cache-control") == "no-store"
        assert blocked_close.json()["blocking_order_ids"] == [str(order_id)]

        # 3. Mark ready -> 201 Created with Cache-Control: no-store
        order.status = OrderStatus.READY.value
        ok_close = client.post(
            "/api/v1/bills/close",
            headers=cashier_hdr,
            json={"table_id": str(table_id), "payment_method": "card"},
        )
        assert ok_close.status_code == 201, ok_close.text
        assert ok_close.headers.get("cache-control") == "no-store"
        bill_id = ok_close.json()["bill_id"]

        # 4. Every GET endpoint in billing-reports-service also emits Cache-Control: no-store
        for path, hdrs in (
            ("/api/v1/bills/active", cashier_hdr),
            (f"/api/v1/bills/table/{table_id}", cashier_hdr),
            ("/api/v1/bills/history", cashier_hdr),
            (f"/api/v1/bills/{bill_id}", cashier_hdr),
            ("/api/v1/reports/revenue?from=2026-12-23&to=2026-12-23", manager_hdr),
        ):
            r = client.get(path, headers=hdrs)
            assert r.status_code == 200, f"{path}: {r.status_code} {r.text}"
            assert r.headers.get("cache-control") == "no-store", f"{path} missing no-store"


def test_day21_m3_gate_nginx_disables_buffering_across_all_five_upstreams() -> None:
    nginx_text = NGINX_CONF.read_text(encoding="utf-8")
    static_text = STATIC_MODE_CONF.read_text(encoding="utf-8")

    assert "ssl_protocols       TLSv1.3;" in nginx_text

    for location_header in (
        "location ^~ /api/v1/auth",
        "location ~ ^/api/v1/(menu|tables|audit-logs)(/|$)",
        "location ~ ^/api/v1/(orders|qr)(/|$)",
        "location ~ ^/api/v1/(bills|reports)(/|$)",
        "location ^~ /ws",
    ):
        block = _extract_location_block(nginx_text, location_header)
        assert re.search(r"proxy_buffering\s+off;", block) is not None, (
            f"Expected `proxy_buffering off;` in Nginx block {location_header!r}"
        )

    # SPA index fallback must remain non-cacheable with full security headers
    index_block = _extract_location_block(static_text, "location = /index.html")
    assert "no-cache, no-store, must-revalidate" in index_block
    assert "Strict-Transport-Security" in index_block
