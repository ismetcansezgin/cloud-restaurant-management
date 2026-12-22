"""Day 20 unit tests: Manager revenue chart totals match billing-reports-service SQL queries.

Validates across deterministic multi-day seeded test data (`2026-11-09`..`2026-11-15` UTC):
1. Multi-day KPIs (`total_revenue`, `total_subtotal`, `total_tax`, `closed_bill_count`,
   `average_bill_value`, `cash` / `card` breakdown) match exact SQL-equivalent aggregations.
2. Zero-filled `daily_series` matches UTC day buckets (including `23:59:59Z` vs `00:00:00Z`
   midnight boundaries and a zero-bill gap day `2026-11-12`), and Manager chart bar widths
   (`parse_money_cents` / `compute_chart_bar_percent`) satisfy 0% / 100% scaling invariants.
3. `top_items` merges multi-day & price-changed sales per `menu_item_id`, excludes `cancelled`
   and unbilled orders, breaks ties by `(-quantity_sold, -total_revenue, name.casefold())`,
   and reconciles `SUM(top_items.total_revenue) == total_subtotal`.
4. `Cache-Control: no-store`, sub-range slicing, `top_limit`, invalid range `400`, RBAC `403`,
   and strict cross-tenant isolation (`bistro-istanbul` vs `aegean-kitchen`).
"""

from __future__ import annotations

import importlib
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import UUID

from fastapi.testclient import TestClient
from scripts.seed import build_seed_plan
from scripts.verify_manager_revenue_sql import (
    GAP_DAY,
    WINDOW_FROM,
    WINDOW_TO,
    MultiDayRevenueSeedDataset,
    build_multiday_revenue_seed_dataset,
    compute_chart_bar_percent,
    format_money,
    parse_money_cents,
    quantize_money,
    reconcile_revenue_report_with_sql,
)
from sqlalchemy.sql.elements import BinaryExpression, ColumnElement
from sqlalchemy.sql.selectable import Join, Select
from tests.conftest import InMemoryRedis

from shared.models import Bill, Order, OrderItem, OrderStatus, PaymentMethod, Tenant, UserRole
from shared.security import create_access_token

ROOT_DIR = Path(__file__).resolve().parents[2]
BILLING_DIR = ROOT_DIR / "services" / "billing-reports-service"
JWT_SECRET = "unit-test-day20-revenue-secret-32"


@dataclass
class _FakeStore:
    tenants: list[Tenant] = field(default_factory=list)
    bills: list[Bill] = field(default_factory=list)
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

    def all(self) -> list[Any]:
        return list(self._rows)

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
    """In-memory AsyncSession honoring RLS tenant isolation and SQL joins for reports_router."""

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
        criteria = tuple(statement._where_criteria)
        first_from = froms[0]

        if isinstance(first_from, Join):
            left_name = first_from.left.name
            right_name = first_from.right.name
            if left_name == "order_items" and right_name == "orders":
                order_map = {
                    o.id: o for o in self.store.orders if o.tenant_id == self.active_tenant_id
                }
                matched_items: list[OrderItem] = []
                for item in self.store.order_items:
                    if item.tenant_id != self.active_tenant_id:
                        continue
                    order = order_map.get(item.order_id)
                    if order is None:
                        continue
                    if _matches_all({"order_items": item, "orders": order}, criteria):
                        matched_items.append(item)
                matched_items.sort(key=lambda row: (row.created_at, str(row.id)))
                return _ExecuteResult(matched_items)
            raise AssertionError(f"Unhandled join: {left_name} JOIN {right_name}")

        table_name = first_from.name
        if table_name == "tenants":
            rows = [t for t in self.store.tenants if _matches_all({"tenants": t}, criteria)]
            if len(statement.column_descriptions) == 2:
                return _ExecuteResult([(t.tax_rate, t.currency) for t in rows])
            return _ExecuteResult(rows)

        if table_name == "bills":
            rows = [
                b
                for b in self.store.bills
                if b.tenant_id == self.active_tenant_id and _matches_all({"bills": b}, criteria)
            ]
            rows.sort(key=lambda b: (b.closed_at, str(b.id)))
            return _ExecuteResult(rows)

        raise AssertionError(f"Unhandled table: {table_name}")


def _load_billing_app() -> tuple[ModuleType, ModuleType]:
    if str(BILLING_DIR) not in sys.path:
        sys.path.insert(0, str(BILLING_DIR))
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            del sys.modules[name]
    cfg_mod = importlib.import_module("app.config")
    main_mod = importlib.import_module("app.main")
    return cfg_mod, main_mod


def _populate_store(dataset: MultiDayRevenueSeedDataset) -> _FakeStore:
    store = _FakeStore()
    for spec in build_seed_plan():
        store.tenants.append(
            Tenant(
                id=spec.id,
                slug=spec.slug,
                name=spec.name,
                currency=spec.currency,
                tax_rate=spec.tax_rate,
                is_active=True,
            )
        )
    for b in dataset.bills:
        store.bills.append(
            Bill(
                id=b.id,
                tenant_id=b.tenant_id,
                table_id=b.table_id,
                cashier_user_id=b.cashier_user_id,
                subtotal=b.subtotal,
                tax_rate=b.tax_rate,
                tax_amount=b.tax_amount,
                grand_total=b.grand_total,
                payment_method=b.payment_method.value,
                closed_at=b.closed_at,
            )
        )
    for o in dataset.orders:
        store.orders.append(
            Order(
                id=o.id,
                tenant_id=o.tenant_id,
                table_id=o.table_id,
                bill_id=o.bill_id,
                created_by_user_id=o.created_by_user_id,
                source=o.source.value,
                status=o.status.value,
                subtotal=o.subtotal,
                created_at=o.created_at,
                updated_at=o.created_at,
            )
        )
        for item in o.items:
            store.order_items.append(
                OrderItem(
                    id=item.id,
                    tenant_id=o.tenant_id,
                    order_id=o.id,
                    menu_item_id=item.menu_item_id,
                    item_name=item.item_name,
                    quantity=item.quantity,
                    unit_price=item.unit_price,
                    line_total=item.line_total,
                    notes=None,
                    created_at=o.created_at,
                )
            )
    return store


def _compute_reference_sql_truth(
    dataset: MultiDayRevenueSeedDataset,
    *,
    tenant_id: UUID,
    date_from: date,
    date_to: date,
    top_limit: int = 10,
) -> dict[str, Any]:
    """Independent reference calculation mirroring raw PostgreSQL SQL aggregations."""
    start_utc = datetime(date_from.year, date_from.month, date_from.day, tzinfo=UTC)
    end_exclusive_utc = datetime(date_to.year, date_to.month, date_to.day, tzinfo=UTC) + timedelta(
        days=1
    )

    matching_bills = [
        b
        for b in dataset.bills
        if b.tenant_id == tenant_id and start_utc <= b.closed_at < end_exclusive_utc
    ]
    total_rev = quantize_money(sum((b.grand_total for b in matching_bills), start=Decimal("0.00")))
    total_sub = quantize_money(sum((b.subtotal for b in matching_bills), start=Decimal("0.00")))
    total_tax = quantize_money(sum((b.tax_amount for b in matching_bills), start=Decimal("0.00")))
    cash_total = quantize_money(
        sum(
            (b.grand_total for b in matching_bills if b.payment_method == PaymentMethod.CASH),
            start=Decimal("0.00"),
        )
    )
    card_total = quantize_money(
        sum(
            (b.grand_total for b in matching_bills if b.payment_method == PaymentMethod.CARD),
            start=Decimal("0.00"),
        )
    )
    count = len(matching_bills)
    avg = quantize_money(total_rev / Decimal(count)) if count > 0 else Decimal("0.00")

    daily_series: list[dict[str, Any]] = []
    cursor = date_from
    while cursor <= date_to:
        day_bills = [b for b in matching_bills if b.closed_at.astimezone(UTC).date() == cursor]
        day_rev = quantize_money(sum((b.grand_total for b in day_bills), start=Decimal("0.00")))
        daily_series.append(
            {
                "date": cursor.isoformat(),
                "revenue": format_money(day_rev),
                "bill_count": len(day_bills),
            }
        )
        cursor += timedelta(days=1)

    bill_id_set = {b.id for b in matching_bills}
    by_item: dict[UUID, list[Any]] = {}
    for order in dataset.orders:
        if (
            order.tenant_id != tenant_id
            or order.status != OrderStatus.PAID
            or order.bill_id not in bill_id_set
        ):
            continue
        for item in order.items:
            if item.menu_item_id not in by_item:
                by_item[item.menu_item_id] = [item.item_name, 0, Decimal("0.00")]
            by_item[item.menu_item_id][1] += item.quantity
            by_item[item.menu_item_id][2] = quantize_money(
                by_item[item.menu_item_id][2] + item.line_total
            )

    ranked_items = sorted(
        (
            {
                "menu_item_id": str(mid),
                "name": name,
                "quantity_sold": qty,
                "total_revenue": format_money(rev),
            }
            for mid, (name, qty, rev) in by_item.items()
        ),
        key=lambda row: (
            -row["quantity_sold"],
            -Decimal(row["total_revenue"]),
            row["name"].casefold(),
        ),
    )[:top_limit]

    return {
        "from": date_from.isoformat(),
        "to": date_to.isoformat(),
        "currency": "TRY",
        "summary": {
            "total_revenue": format_money(total_rev),
            "total_subtotal": format_money(total_sub),
            "total_tax": format_money(total_tax),
            "closed_bill_count": count,
            "average_bill_value": format_money(avg),
            "payment_breakdown": {
                "cash": format_money(cash_total),
                "card": format_money(card_total),
            },
        },
        "daily_series": daily_series,
        "top_items": ranked_items,
    }


def _auth_headers(tenant_id: UUID, user_id: UUID, role: UserRole, settings: Any) -> dict[str, str]:
    token = create_access_token(
        user_id=user_id,
        tenant_id=tenant_id,
        role=role,
        settings=settings,
    )
    return {"Authorization": f"Bearer {token}"}


def test_day20_multiday_revenue_chart_reconciles_with_sql_across_windows_and_tenants() -> None:
    dataset = build_multiday_revenue_seed_dataset()
    store = _populate_store(dataset)
    plan = {spec.slug: spec for spec in build_seed_plan()}
    bistro = plan["bistro-istanbul"]
    aegean = plan["aegean-kitchen"]

    cfg_mod, main_mod = _load_billing_app()
    settings = cfg_mod.BillingReportsServiceSettings(jwt_secret_key=JWT_SECRET)
    app = main_mod.create_app(
        settings=settings,
        redis_client=InMemoryRedis(),
        db_session_factory=lambda: _FakeAsyncSession(store),
    )

    bistro_users = {u.role: u.id for u in bistro.users}
    aegean_users = {u.role: u.id for u in aegean.users}
    mgr_a = _auth_headers(bistro.id, bistro_users[UserRole.MANAGER], UserRole.MANAGER, settings)
    mgr_b = _auth_headers(aegean.id, aegean_users[UserRole.MANAGER], UserRole.MANAGER, settings)

    with TestClient(app) as client:
        # 1. Full 5-day UTC window for Bistro Istanbul (excludes 11-09, 11-15, cancelled, Tenant B)
        res_5d = client.get(
            "/api/v1/reports/revenue",
            params={"from": WINDOW_FROM.isoformat(), "to": WINDOW_TO.isoformat(), "top_limit": 10},
            headers=mgr_a,
        )
        assert res_5d.status_code == 200, res_5d.text
        assert res_5d.headers.get("cache-control") == "no-store"
        body_5d = res_5d.json()

        truth_5d = _compute_reference_sql_truth(
            dataset, tenant_id=bistro.id, date_from=WINDOW_FROM, date_to=WINDOW_TO, top_limit=10
        )
        assert reconcile_revenue_report_with_sql(body_5d, truth_5d) == []

        # Verify exact known arithmetic across the 5-day seeded window
        assert body_5d["summary"] == {
            "total_revenue": "3498.06",
            "total_subtotal": "3180.05",
            "total_tax": "318.01",
            "closed_bill_count": 6,
            "average_bill_value": "583.01",
            "payment_breakdown": {"cash": "1419.06", "card": "2079.00"},
        }
        assert body_5d["daily_series"] == [
            {"date": "2026-11-10", "revenue": "1298.00", "bill_count": 2},
            {"date": "2026-11-11", "revenue": "473.00", "bill_count": 1},
            {"date": "2026-11-12", "revenue": "0.00", "bill_count": 0},
            {"date": "2026-11-13", "revenue": "1358.56", "bill_count": 2},
            {"date": "2026-11-14", "revenue": "368.50", "bill_count": 1},
        ]

        # Top items: merges Adana price change (260.00 + 275.05), excludes cancelled Iskender
        actual_top = [
            (i["name"], i["quantity_sold"], i["total_revenue"]) for i in body_5d["top_items"]
        ]
        assert actual_top == [
            ("Ayran", 8, "320.00"),
            ("Mercimek Corbasi", 5, "425.00"),
            ("Adana Kebap", 4, "1055.05"),
            ("Iskender Kebap", 3, "885.00"),
            ("Kunefe", 3, "495.00"),
        ]
        # Sum of all sold item line totals equals bill total_subtotal down to the cent
        top_rev_sum = quantize_money(
            sum((Decimal(i["total_revenue"]) for i in body_5d["top_items"]), start=Decimal("0.00"))
        )
        assert format_money(top_rev_sum) == body_5d["summary"]["total_subtotal"]

        # 2. UTC midnight boundary isolation: 2026-11-10 (23:59:59Z) vs 2026-11-11 (00:00:00Z)
        for boundary_day in (date(2026, 11, 10), date(2026, 11, 11), GAP_DAY):
            day_res = client.get(
                "/api/v1/reports/revenue",
                params={"from": boundary_day.isoformat(), "to": boundary_day.isoformat()},
                headers=mgr_a,
            )
            assert day_res.status_code == 200
            assert day_res.headers.get("cache-control") == "no-store"
            day_truth = _compute_reference_sql_truth(
                dataset, tenant_id=bistro.id, date_from=boundary_day, date_to=boundary_day
            )
            assert reconcile_revenue_report_with_sql(day_res.json(), day_truth) == []

        # 3. Widened 7-day window (2026-11-09..2026-11-15) picks up out-of-window boundary bills
        res_7d = client.get(
            "/api/v1/reports/revenue",
            params={"from": "2026-11-09", "to": "2026-11-15"},
            headers=mgr_a,
        )
        assert res_7d.status_code == 200
        truth_7d = _compute_reference_sql_truth(
            dataset, tenant_id=bistro.id, date_from=date(2026, 11, 9), date_to=date(2026, 11, 15)
        )
        assert reconcile_revenue_report_with_sql(res_7d.json(), truth_7d) == []
        assert res_7d.json()["summary"]["closed_bill_count"] == 8

        # 4. top_limit truncation matches SQL LIMIT 2
        res_top2 = client.get(
            "/api/v1/reports/revenue",
            params={"from": WINDOW_FROM.isoformat(), "to": WINDOW_TO.isoformat(), "top_limit": 2},
            headers=mgr_a,
        )
        assert res_top2.status_code == 200
        truth_top2 = _compute_reference_sql_truth(
            dataset, tenant_id=bistro.id, date_from=WINDOW_FROM, date_to=WINDOW_TO, top_limit=2
        )
        assert reconcile_revenue_report_with_sql(res_top2.json(), truth_top2) == []
        assert len(res_top2.json()["top_items"]) == 2

        # 5. Tenant B (Aegean Kitchen) sees ONLY its own bills (including on Bistro's gap day!)
        res_b = client.get(
            "/api/v1/reports/revenue",
            params={"from": WINDOW_FROM.isoformat(), "to": WINDOW_TO.isoformat()},
            headers=mgr_b,
        )
        assert res_b.status_code == 200
        assert res_b.headers.get("cache-control") == "no-store"
        truth_b = _compute_reference_sql_truth(
            dataset, tenant_id=aegean.id, date_from=WINDOW_FROM, date_to=WINDOW_TO
        )
        assert reconcile_revenue_report_with_sql(res_b.json(), truth_b) == []
        assert res_b.json()["summary"]["closed_bill_count"] == 2
        gap_day_b = next(pt for pt in res_b.json()["daily_series"] if pt["date"] == "2026-11-12")
        assert gap_day_b["bill_count"] == 1
        assert gap_day_b["revenue"] == "775.50"

        # 6. RBAC (waiter/chef/cashier -> 403) and date-range validation (400)
        for denied_role in (UserRole.WAITER, UserRole.CHEF, UserRole.CASHIER):
            denied_hdr = _auth_headers(bistro.id, bistro_users[denied_role], denied_role, settings)
            r = client.get(
                "/api/v1/reports/revenue",
                params={"from": WINDOW_FROM.isoformat(), "to": WINDOW_TO.isoformat()},
                headers=denied_hdr,
            )
            assert r.status_code == 403

        bad_order = client.get(
            "/api/v1/reports/revenue",
            params={"from": "2026-11-14", "to": "2026-11-10"},
            headers=mgr_a,
        )
        assert bad_order.status_code == 400

        bad_span = client.get(
            "/api/v1/reports/revenue",
            params={"from": "2025-01-01", "to": "2026-12-31"},
            headers=mgr_a,
        )
        assert bad_span.status_code == 400


def test_day20_reconciler_detects_chart_or_sql_drift_and_mirrors_manager_bar_scaling() -> None:
    assert parse_money_cents("1358.56") == 135856
    assert parse_money_cents("0.00") == 0
    assert compute_chart_bar_percent(0, 135856) == 0
    assert compute_chart_bar_percent(135856, 135856) == 100
    assert compute_chart_bar_percent(100, 135856) == 4  # minimum visible non-zero bar width

    dataset = build_multiday_revenue_seed_dataset()
    truth = _compute_reference_sql_truth(
        dataset, tenant_id=dataset.tenant_a_id, date_from=WINDOW_FROM, date_to=WINDOW_TO
    )
    assert reconcile_revenue_report_with_sql(truth, truth) == []

    # Mutating a single cent in a daily bar or payment split must be flagged immediately
    drifted = {
        **truth,
        "summary": {
            **truth["summary"],
            "payment_breakdown": {"cash": "1419.05", "card": "2079.00"},
        },
    }
    diffs = reconcile_revenue_report_with_sql(drifted, truth)
    assert any("cash" in err for err in diffs)
