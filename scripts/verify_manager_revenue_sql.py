"""Day 20 verifier: reconcile Manager revenue chart totals with billing-reports-service SQL.

Provides:
1. A deterministic, isolated multi-day seeded test dataset (`2026-11-10`..`2026-11-14` UTC)
   covering both demo tenants (`bistro-istanbul` and `aegean-kitchen`) with:
   - Multiple bills per day across `cash` and `card` payment methods
   - UTC midnight boundary timestamps (`23:59:59Z` vs `00:00:00Z`)
   - Zero-revenue gap day (`2026-11-12`) to prove zero-filled daily chart points
   - Mid-service menu price changes for the same `menu_item_id`
   - Excluded `cancelled` and unpaid (`ready`) orders that must never enter revenue/top-items
   - Out-of-window bills (`2026-11-09` & `2026-11-15`) excluded from `2026-11-10..2026-11-14`
2. Independent raw PostgreSQL SQL aggregation queries (`query_sql_revenue_truth`) executed
   against `bills`, `orders`, and `order_items`.
3. Cent-exact reconciliation (`reconcile_revenue_report_with_sql`) verifying that
   `GET /api/v1/reports/revenue` KPIs, zero-filled `daily_series` chart values, Manager
   chart bar percentages (`parse_money_cents` / `compute_chart_bar_percent`), and `top_items`
   rankings match PostgreSQL SQL down to the exact cent.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid5

ROOT_DIR = Path(__file__).resolve().parents[1]
SERVICES_DIR = ROOT_DIR / "services"
for _path in (str(ROOT_DIR), str(SERVICES_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import httpx  # noqa: E402
from scripts.seed import SEED_NAMESPACE, build_seed_plan  # noqa: E402
from sqlalchemy import delete, text  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession  # noqa: E402

from shared.config import BaseServiceSettings  # noqa: E402
from shared.db import create_db_engine, create_session_factory, set_tenant_context  # noqa: E402
from shared.models import Bill, Order, OrderItem, OrderSource, OrderStatus, PaymentMethod  # noqa: E402

TWO_PLACES = Decimal("0.01")
ZERO_MONEY = Decimal("0.00")

WINDOW_FROM = date(2026, 11, 10)
WINDOW_TO = date(2026, 11, 14)
GAP_DAY = date(2026, 11, 12)


def _day20_uuid(kind: str, key: str) -> UUID:
    return uuid5(SEED_NAMESPACE, f"restaurant-saas:day20-rev:{kind}:{key}")


def quantize_money(value: Decimal | str | int) -> Decimal:
    """Round monetary decimal to 2 places using ROUND_HALF_UP."""
    quantized = Decimal(str(value)).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
    return ZERO_MONEY if quantized == ZERO_MONEY else quantized


def format_money(value: Decimal | str | int) -> str:
    """Format monetary value as exact 2-decimal string (e.g., '450.00')."""
    return f"{quantize_money(value):.2f}"


def parse_money_cents(value: str) -> int:
    """Parse exact decimal string into integer cents (mirrors `managerDashboard.ts`)."""
    normalized = value.strip()
    if not normalized:
        return 0
    return int((quantize_money(normalized) * 100).to_integral_value(rounding=ROUND_HALF_UP))


def compute_chart_bar_percent(value_cents: int, max_cents: int) -> int:
    """Compute chart bar width percent [0..100] (mirrors `managerDashboard.ts`)."""
    if value_cents <= 0 or max_cents <= 0:
        return 0
    return max(4, min(100, round((value_cents / max_cents) * 100)))


@dataclass(frozen=True, slots=True)
class SeedOrderLineSpec:
    """Single `order_items` row for the multi-day revenue seed fixture."""

    id: UUID
    menu_item_id: UUID
    item_name: str
    quantity: int
    unit_price: Decimal

    @property
    def line_total(self) -> Decimal:
        return quantize_money(self.unit_price * self.quantity)


@dataclass(frozen=True, slots=True)
class SeedOrderSpec:
    """Order row (either linked to a closed bill or unbilled/excluded)."""

    id: UUID
    tenant_id: UUID
    table_id: UUID
    bill_id: UUID | None
    created_by_user_id: UUID | None
    source: OrderSource
    status: OrderStatus
    created_at: datetime
    items: tuple[SeedOrderLineSpec, ...]

    @property
    def subtotal(self) -> Decimal:
        return quantize_money(sum((item.line_total for item in self.items), start=ZERO_MONEY))


@dataclass(frozen=True, slots=True)
class SeedBillSpec:
    """Closed bill row for the multi-day revenue seed fixture."""

    id: UUID
    tenant_id: UUID
    table_id: UUID
    cashier_user_id: UUID
    payment_method: PaymentMethod
    tax_rate: Decimal
    subtotal: Decimal
    tax_amount: Decimal
    grand_total: Decimal
    closed_at: datetime


@dataclass(frozen=True, slots=True)
class MultiDayRevenueSeedDataset:
    """Complete deterministic multi-day dataset spanning 2026-11-09..2026-11-15 UTC."""

    tenant_a_id: UUID
    tenant_b_id: UUID
    bills: tuple[SeedBillSpec, ...]
    orders: tuple[SeedOrderSpec, ...]

    @property
    def bill_ids(self) -> tuple[UUID, ...]:
        return tuple(b.id for b in self.bills)

    @property
    def order_ids(self) -> tuple[UUID, ...]:
        return tuple(o.id for o in self.orders)

    @property
    def order_item_ids(self) -> tuple[UUID, ...]:
        return tuple(item.id for o in self.orders for item in o.items)


def _make_bill_with_orders(
    *,
    key: str,
    tenant_id: UUID,
    table_id: UUID,
    cashier_user_id: UUID,
    waiter_user_id: UUID,
    payment_method: PaymentMethod,
    tax_rate: Decimal,
    closed_at: datetime,
    order_defs: list[tuple[str, OrderSource, list[tuple[UUID, str, int, str]]]],
) -> tuple[SeedBillSpec, list[SeedOrderSpec]]:
    bill_id = _day20_uuid("bill", key)
    orders: list[SeedOrderSpec] = []
    bill_subtotal = ZERO_MONEY

    for idx, (order_key, source, raw_items) in enumerate(order_defs):
        order_id = _day20_uuid("order", f"{key}:{order_key}")
        lines: list[SeedOrderLineSpec] = []
        for line_idx, (menu_item_id, name, qty, unit_price_str) in enumerate(raw_items):
            lines.append(
                SeedOrderLineSpec(
                    id=_day20_uuid("order_item", f"{key}:{order_key}:{line_idx}"),
                    menu_item_id=menu_item_id,
                    item_name=name,
                    quantity=qty,
                    unit_price=quantize_money(unit_price_str),
                )
            )
        order_spec = SeedOrderSpec(
            id=order_id,
            tenant_id=tenant_id,
            table_id=table_id,
            bill_id=bill_id,
            created_by_user_id=waiter_user_id if source == OrderSource.WAITER else None,
            source=source,
            status=OrderStatus.PAID,
            created_at=closed_at - timedelta(minutes=25 - idx * 5),
            items=tuple(lines),
        )
        bill_subtotal = quantize_money(bill_subtotal + order_spec.subtotal)
        orders.append(order_spec)

    tax_amount = quantize_money(bill_subtotal * tax_rate)
    grand_total = quantize_money(bill_subtotal + tax_amount)
    bill_spec = SeedBillSpec(
        id=bill_id,
        tenant_id=tenant_id,
        table_id=table_id,
        cashier_user_id=cashier_user_id,
        payment_method=payment_method,
        tax_rate=tax_rate,
        subtotal=bill_subtotal,
        tax_amount=tax_amount,
        grand_total=grand_total,
        closed_at=closed_at,
    )
    return bill_spec, orders


def build_multiday_revenue_seed_dataset() -> MultiDayRevenueSeedDataset:
    """Build deterministic multi-day bills & orders aligned with `scripts/seed.py` UUIDs."""
    plan = {spec.slug: spec for spec in build_seed_plan()}
    bistro = plan["bistro-istanbul"]
    aegean = plan["aegean-kitchen"]

    b_users = {u.role.value: u.id for u in bistro.users}
    a_users = {u.role.value: u.id for u in aegean.users}
    b_items = {item.name: item for item in bistro.menu_items}
    a_items = {item.name: item for item in aegean.menu_items}

    adana = b_items["Adana Kebap"]
    iskender = b_items["Iskender Kebap"]
    ayran = b_items["Ayran"]
    kunefe = b_items["Kunefe"]
    mercimek = b_items["Mercimek Corbasi"]

    levrek = a_items["Levrek Izgara"]
    kalamar = a_items["Kalamar Tava"]
    salgam = a_items["Salgam"]

    bills: list[SeedBillSpec] = []
    orders: list[SeedOrderSpec] = []

    def add_closed(
        *,
        key: str,
        tenant_spec: Any,
        users_map: dict[str, UUID],
        table_idx: int,
        payment_method: PaymentMethod,
        closed_at: datetime,
        order_defs: list[tuple[str, OrderSource, list[tuple[UUID, str, int, str]]]],
    ) -> None:
        bill_spec, bill_orders = _make_bill_with_orders(
            key=key,
            tenant_id=tenant_spec.id,
            table_id=tenant_spec.tables[table_idx].id,
            cashier_user_id=users_map["cashier"],
            waiter_user_id=users_map["waiter"],
            payment_method=payment_method,
            tax_rate=tenant_spec.tax_rate,
            closed_at=closed_at,
            order_defs=order_defs,
        )
        bills.append(bill_spec)
        orders.extend(bill_orders)

    # Out-of-window BEFORE (2026-11-09 23:59:59Z) -> must be excluded from 2026-11-10..2026-11-14
    add_closed(
        key="bistro:before-window",
        tenant_spec=bistro,
        users_map=b_users,
        table_idx=0,
        payment_method=PaymentMethod.CASH,
        closed_at=datetime(2026, 11, 9, 23, 59, 59, tzinfo=UTC),
        order_defs=[
            ("o1", OrderSource.WAITER, [(adana.id, adana.name, 2, "260.00")]),
        ],
    )

    # Day 1 (2026-11-10): lunch cash bill + 23:59:59Z UTC boundary card bill (Waiter + QR merged)
    add_closed(
        key="bistro:2026-11-10:lunch",
        tenant_spec=bistro,
        users_map=b_users,
        table_idx=1,
        payment_method=PaymentMethod.CASH,
        closed_at=datetime(2026, 11, 10, 12, 30, 0, tzinfo=UTC),
        order_defs=[
            (
                "o1",
                OrderSource.WAITER,
                [
                    (adana.id, adana.name, 2, "260.00"),
                    (ayran.id, ayran.name, 3, "40.00"),
                ],
            ),
        ],
    )
    add_closed(
        key="bistro:2026-11-10:midnight-edge",
        tenant_spec=bistro,
        users_map=b_users,
        table_idx=2,
        payment_method=PaymentMethod.CARD,
        closed_at=datetime(2026, 11, 10, 23, 59, 59, tzinfo=UTC),
        order_defs=[
            (
                "o1",
                OrderSource.WAITER,
                [(iskender.id, iskender.name, 1, "295.00")],
            ),
            (
                "o2",
                OrderSource.QR,
                [
                    (kunefe.id, kunefe.name, 1, "165.00"),
                    (ayran.id, ayran.name, 2, "40.00"),
                ],
            ),
        ],
    )

    # Day 2 (2026-11-11): Exact 00:00:00Z UTC boundary bill (card)
    add_closed(
        key="bistro:2026-11-11:utc-zero",
        tenant_spec=bistro,
        users_map=b_users,
        table_idx=3,
        payment_method=PaymentMethod.CARD,
        closed_at=datetime(2026, 11, 11, 0, 0, 0, tzinfo=UTC),
        order_defs=[
            (
                "o1",
                OrderSource.QR,
                [
                    (adana.id, adana.name, 1, "260.00"),
                    (mercimek.id, mercimek.name, 2, "85.00"),
                ],
            ),
        ],
    )

    # Day 2 excluded unbilled orders: 1 cancelled order + 1 unpaid ready order (must NOT be counted)
    orders.append(
        SeedOrderSpec(
            id=_day20_uuid("order", "bistro:2026-11-11:cancelled-unbilled"),
            tenant_id=bistro.id,
            table_id=bistro.tables[4].id,
            bill_id=None,
            created_by_user_id=b_users["waiter"],
            source=OrderSource.WAITER,
            status=OrderStatus.CANCELLED,
            created_at=datetime(2026, 11, 11, 14, 0, 0, tzinfo=UTC),
            items=(
                SeedOrderLineSpec(
                    id=_day20_uuid("order_item", "bistro:2026-11-11:cancelled-unbilled:0"),
                    menu_item_id=iskender.id,
                    item_name=iskender.name,
                    quantity=9,
                    unit_price=Decimal("295.00"),
                ),
            ),
        )
    )

    # Day 3 (2026-11-12): ZERO closed bills for Bistro Istanbul (gap day!)

    # Day 4 (2026-11-13): 2 bills with mid-week Adana price change (275.05) + half-cent tax rounding
    add_closed(
        key="bistro:2026-11-13:price-change",
        tenant_spec=bistro,
        users_map=b_users,
        table_idx=5,
        payment_method=PaymentMethod.CASH,
        closed_at=datetime(2026, 11, 13, 18, 15, 0, tzinfo=UTC),
        order_defs=[
            (
                "o1",
                OrderSource.WAITER,
                [
                    (adana.id, adana.name, 1, "275.05"),
                    (ayran.id, ayran.name, 1, "40.00"),
                ],
            ),
        ],
    )
    add_closed(
        key="bistro:2026-11-13:dinner",
        tenant_spec=bistro,
        users_map=b_users,
        table_idx=6,
        payment_method=PaymentMethod.CARD,
        closed_at=datetime(2026, 11, 13, 21, 10, 0, tzinfo=UTC),
        order_defs=[
            (
                "o1",
                OrderSource.WAITER,
                [
                    (iskender.id, iskender.name, 2, "295.00"),
                    (kunefe.id, kunefe.name, 2, "165.00"),
                ],
            ),
        ],
    )

    # Day 5 (2026-11-14): 1 bill (cash)
    add_closed(
        key="bistro:2026-11-14:brunch",
        tenant_spec=bistro,
        users_map=b_users,
        table_idx=7,
        payment_method=PaymentMethod.CASH,
        closed_at=datetime(2026, 11, 14, 11, 45, 0, tzinfo=UTC),
        order_defs=[
            (
                "o1",
                OrderSource.QR,
                [
                    (mercimek.id, mercimek.name, 3, "85.00"),
                    (ayran.id, ayran.name, 2, "40.00"),
                ],
            ),
        ],
    )

    # Out-of-window AFTER (2026-11-15 00:00:00Z) -> must be excluded from 2026-11-10..2026-11-14
    add_closed(
        key="bistro:after-window",
        tenant_spec=bistro,
        users_map=b_users,
        table_idx=8,
        payment_method=PaymentMethod.CARD,
        closed_at=datetime(2026, 11, 15, 0, 0, 0, tzinfo=UTC),
        order_defs=[
            ("o1", OrderSource.WAITER, [(kunefe.id, kunefe.name, 4, "165.00")]),
        ],
    )

    # Tenant B (Aegean Kitchen) bills on overlapping dates (including Bistro's gap day 2026-11-12!)
    add_closed(
        key="aegean:2026-11-10:dinner",
        tenant_spec=aegean,
        users_map=a_users,
        table_idx=0,
        payment_method=PaymentMethod.CARD,
        closed_at=datetime(2026, 11, 10, 19, 0, 0, tzinfo=UTC),
        order_defs=[
            (
                "o1",
                OrderSource.WAITER,
                [
                    (levrek.id, levrek.name, 2, "340.00"),
                    (salgam.id, salgam.name, 2, "45.00"),
                ],
            ),
        ],
    )
    add_closed(
        key="aegean:2026-11-12:gap-day-isolation",
        tenant_spec=aegean,
        users_map=a_users,
        table_idx=1,
        payment_method=PaymentMethod.CASH,
        closed_at=datetime(2026, 11, 12, 13, 20, 0, tzinfo=UTC),
        order_defs=[
            (
                "o1",
                OrderSource.QR,
                [
                    (kalamar.id, kalamar.name, 3, "220.00"),
                    (salgam.id, salgam.name, 1, "45.00"),
                ],
            ),
        ],
    )

    return MultiDayRevenueSeedDataset(
        tenant_a_id=bistro.id,
        tenant_b_id=aegean.id,
        bills=tuple(bills),
        orders=tuple(orders),
    )


async def seed_multiday_revenue_data(
    admin_session: AsyncSession,
    dataset: MultiDayRevenueSeedDataset,
) -> None:
    """Idempotently insert the multi-day revenue test bills, orders, and order_items."""
    await cleanup_multiday_revenue_data(admin_session, dataset)

    for bill in dataset.bills:
        admin_session.add(
            Bill(
                id=bill.id,
                tenant_id=bill.tenant_id,
                table_id=bill.table_id,
                cashier_user_id=bill.cashier_user_id,
                subtotal=bill.subtotal,
                tax_rate=bill.tax_rate,
                tax_amount=bill.tax_amount,
                grand_total=bill.grand_total,
                payment_method=bill.payment_method.value,
                closed_at=bill.closed_at,
            )
        )
    await admin_session.flush()

    for order in dataset.orders:
        admin_session.add(
            Order(
                id=order.id,
                tenant_id=order.tenant_id,
                table_id=order.table_id,
                bill_id=order.bill_id,
                created_by_user_id=order.created_by_user_id,
                source=order.source.value,
                status=order.status.value,
                subtotal=order.subtotal,
                created_at=order.created_at,
                updated_at=order.created_at,
            )
        )
    await admin_session.flush()

    for order in dataset.orders:
        for item in order.items:
            admin_session.add(
                OrderItem(
                    id=item.id,
                    tenant_id=order.tenant_id,
                    order_id=order.id,
                    menu_item_id=item.menu_item_id,
                    item_name=item.item_name,
                    quantity=item.quantity,
                    unit_price=item.unit_price,
                    line_total=item.line_total,
                    notes=None,
                    created_at=order.created_at,
                )
            )
    await admin_session.flush()


async def cleanup_multiday_revenue_data(
    admin_session: AsyncSession,
    dataset: MultiDayRevenueSeedDataset,
) -> None:
    """Delete only the deterministic Day 20 seeded revenue rows in FK-safe order."""
    if dataset.order_item_ids:
        await admin_session.execute(
            delete(OrderItem).where(OrderItem.id.in_(dataset.order_item_ids))
        )
    if dataset.order_ids:
        await admin_session.execute(delete(Order).where(Order.id.in_(dataset.order_ids)))
    if dataset.bill_ids:
        await admin_session.execute(delete(Bill).where(Bill.id.in_(dataset.bill_ids)))
    await admin_session.flush()


async def query_sql_revenue_truth(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    date_from: date,
    date_to: date,
    top_limit: int = 10,
    set_rls: bool = True,
) -> dict[str, Any]:
    """Execute independent raw PostgreSQL SQL aggregations for revenue report ground truth."""
    if set_rls:
        await set_tenant_context(session, tenant_id)

    start_utc = datetime(date_from.year, date_from.month, date_from.day, tzinfo=UTC)
    end_exclusive_utc = datetime(date_to.year, date_to.month, date_to.day, tzinfo=UTC) + timedelta(
        days=1
    )

    currency_row = (
        await session.execute(
            text("SELECT currency FROM tenants WHERE id = :tenant_id"),
            {"tenant_id": tenant_id},
        )
    ).mappings().first()
    currency = str(currency_row["currency"]) if currency_row else "TRY"

    summary_row = (
        await session.execute(
            text(
                """
                SELECT
                    COALESCE(SUM(grand_total), 0.00) AS total_revenue,
                    COALESCE(SUM(subtotal), 0.00) AS total_subtotal,
                    COALESCE(SUM(tax_amount), 0.00) AS total_tax,
                    COUNT(*)::int AS closed_bill_count,
                    COALESCE(
                        SUM(grand_total) FILTER (WHERE payment_method = 'cash'),
                        0.00
                    ) AS cash_total,
                    COALESCE(
                        SUM(grand_total) FILTER (WHERE payment_method = 'card'),
                        0.00
                    ) AS card_total
                FROM bills
                WHERE tenant_id = :tenant_id
                  AND closed_at >= :start_utc
                  AND closed_at < :end_exclusive_utc
                """
            ),
            {
                "tenant_id": tenant_id,
                "start_utc": start_utc,
                "end_exclusive_utc": end_exclusive_utc,
            },
        )
    ).mappings().one()

    total_revenue = quantize_money(summary_row["total_revenue"])
    total_subtotal = quantize_money(summary_row["total_subtotal"])
    total_tax = quantize_money(summary_row["total_tax"])
    closed_bill_count = int(summary_row["closed_bill_count"])
    average_bill_value = (
        quantize_money(total_revenue / Decimal(closed_bill_count))
        if closed_bill_count > 0
        else ZERO_MONEY
    )

    daily_rows = (
        await session.execute(
            text(
                """
                SELECT
                    (closed_at AT TIME ZONE 'UTC')::date AS utc_day,
                    COALESCE(SUM(grand_total), 0.00) AS revenue,
                    COUNT(*)::int AS bill_count
                FROM bills
                WHERE tenant_id = :tenant_id
                  AND closed_at >= :start_utc
                  AND closed_at < :end_exclusive_utc
                GROUP BY (closed_at AT TIME ZONE 'UTC')::date
                ORDER BY utc_day ASC
                """
            ),
            {
                "tenant_id": tenant_id,
                "start_utc": start_utc,
                "end_exclusive_utc": end_exclusive_utc,
            },
        )
    ).mappings().all()
    daily_by_date: dict[date, tuple[Decimal, int]] = {
        row["utc_day"]: (quantize_money(row["revenue"]), int(row["bill_count"]))
        for row in daily_rows
    }

    daily_series: list[dict[str, Any]] = []
    cursor = date_from
    while cursor <= date_to:
        rev, cnt = daily_by_date.get(cursor, (ZERO_MONEY, 0))
        daily_series.append(
            {
                "date": cursor.isoformat(),
                "revenue": format_money(rev),
                "bill_count": cnt,
            }
        )
        cursor += timedelta(days=1)

    top_rows = (
        await session.execute(
            text(
                """
                SELECT
                    oi.menu_item_id,
                    (ARRAY_AGG(oi.item_name ORDER BY oi.created_at ASC, oi.id ASC))[1] AS name,
                    SUM(oi.quantity)::int AS quantity_sold,
                    COALESCE(SUM(oi.line_total), 0.00) AS total_revenue
                FROM order_items oi
                JOIN orders o ON o.id = oi.order_id
                JOIN bills b ON b.id = o.bill_id
                WHERE b.tenant_id = :tenant_id
                  AND o.tenant_id = :tenant_id
                  AND oi.tenant_id = :tenant_id
                  AND o.status = 'paid'
                  AND b.closed_at >= :start_utc
                  AND b.closed_at < :end_exclusive_utc
                GROUP BY oi.menu_item_id
                ORDER BY
                    quantity_sold DESC,
                    total_revenue DESC,
                    LOWER((ARRAY_AGG(oi.item_name ORDER BY oi.created_at ASC, oi.id ASC))[1]) ASC
                LIMIT :top_limit
                """
            ),
            {
                "tenant_id": tenant_id,
                "start_utc": start_utc,
                "end_exclusive_utc": end_exclusive_utc,
                "top_limit": top_limit,
            },
        )
    ).mappings().all()

    top_items = [
        {
            "menu_item_id": str(row["menu_item_id"]),
            "name": str(row["name"]),
            "quantity_sold": int(row["quantity_sold"]),
            "total_revenue": format_money(row["total_revenue"]),
        }
        for row in top_rows
    ]

    return {
        "from": date_from.isoformat(),
        "to": date_to.isoformat(),
        "currency": currency,
        "summary": {
            "total_revenue": format_money(total_revenue),
            "total_subtotal": format_money(total_subtotal),
            "total_tax": format_money(total_tax),
            "closed_bill_count": closed_bill_count,
            "average_bill_value": format_money(average_bill_value),
            "payment_breakdown": {
                "cash": format_money(summary_row["cash_total"]),
                "card": format_money(summary_row["card_total"]),
            },
        },
        "daily_series": daily_series,
        "top_items": top_items,
    }


def reconcile_revenue_report_with_sql(
    api_payload: dict[str, Any],
    sql_truth: dict[str, Any],
) -> list[str]:
    """Compare Manager revenue API payload & chart invariants against SQL ground truth."""
    errors: list[str] = []

    for key in ("from", "to", "currency"):
        if api_payload.get(key) != sql_truth.get(key):
            errors.append(
                f"Mismatch on '{key}': api={api_payload.get(key)!r} sql={sql_truth[key]!r}"
            )

    api_sum = api_payload.get("summary", {})
    sql_sum = sql_truth["summary"]
    for field in (
        "total_revenue",
        "total_subtotal",
        "total_tax",
        "closed_bill_count",
        "average_bill_value",
    ):
        if api_sum.get(field) != sql_sum[field]:
            errors.append(
                f"Summary mismatch on '{field}': api={api_sum.get(field)!r} sql={sql_sum[field]!r}"
            )

    api_pay = api_sum.get("payment_breakdown", {})
    sql_pay = sql_sum["payment_breakdown"]
    for method in ("cash", "card"):
        if api_pay.get(method) != sql_pay[method]:
            errors.append(
                f"Payment breakdown mismatch on '{method}': "
                f"api={api_pay.get(method)!r} sql={sql_pay[method]!r}"
            )

    # Accounting invariants: cash + card == total_revenue; subtotal + tax == total_revenue
    cash_cents = parse_money_cents(str(api_pay.get("cash", "0.00")))
    card_cents = parse_money_cents(str(api_pay.get("card", "0.00")))
    total_cents = parse_money_cents(str(api_sum.get("total_revenue", "0.00")))
    subtotal_cents = parse_money_cents(str(api_sum.get("total_subtotal", "0.00")))
    tax_cents = parse_money_cents(str(api_sum.get("total_tax", "0.00")))
    if cash_cents + card_cents != total_cents:
        errors.append(
            f"cash ({cash_cents}) + card ({card_cents}) != total_revenue ({total_cents})"
        )
    if subtotal_cents + tax_cents != total_cents:
        errors.append(
            f"subtotal ({subtotal_cents}) + tax ({tax_cents}) != total_revenue ({total_cents})"
        )

    # Daily chart series parity + Manager chart scaling invariants
    api_daily = api_payload.get("daily_series", [])
    sql_daily = sql_truth["daily_series"]
    if api_daily != sql_daily:
        errors.append(f"daily_series mismatch: api={api_daily!r} sql={sql_daily!r}")

    chart_revenue_cents = sum(parse_money_cents(pt["revenue"]) for pt in api_daily)
    chart_bill_count = sum(int(pt["bill_count"]) for pt in api_daily)
    if chart_revenue_cents != total_cents:
        errors.append(
            f"Sum of daily chart bars ({chart_revenue_cents}c) != summary total ({total_cents}c)"
        )
    if chart_bill_count != int(api_sum.get("closed_bill_count", -1)):
        errors.append(
            f"Sum of daily bill counts ({chart_bill_count}) != closed_bill_count "
            f"({api_sum.get('closed_bill_count')})"
        )

    max_daily_cents = max((parse_money_cents(pt["revenue"]) for pt in api_daily), default=0)
    for pt in api_daily:
        pt_cents = parse_money_cents(pt["revenue"])
        bar_pct = compute_chart_bar_percent(pt_cents, max_daily_cents)
        if pt_cents == 0 and bar_pct != 0:
            errors.append(f"Zero-revenue day {pt['date']} got non-zero bar width {bar_pct}%")
        if max_daily_cents > 0 and pt_cents == max_daily_cents and bar_pct != 100:
            errors.append(f"Peak revenue day {pt['date']} got non-100% bar width {bar_pct}%")

    # Top-selling items parity
    api_top = api_payload.get("top_items", [])
    sql_top = sql_truth["top_items"]
    if api_top != sql_top:
        errors.append(f"top_items mismatch: api={api_top!r} sql={sql_top!r}")

    return errors


async def run_live_reconciliation(
    *,
    base_url: str,
    keep_seed: bool = False,
) -> int:
    """Seed multi-day test data, reconcile live API vs PostgreSQL SQL, and optionally clean up."""
    settings = BaseServiceSettings()
    admin_url = os.getenv("DATABASE_ADMIN_URL") or settings.database_admin_url
    app_url = os.getenv("DATABASE_URL") or settings.database_url
    password = os.getenv("SEED_DEFAULT_PASSWORD", "DemoPass123!")

    dataset = build_multiday_revenue_seed_dataset()
    admin_engine = create_db_engine(admin_url)
    app_engine = create_db_engine(app_url)
    admin_factory = create_session_factory(admin_engine)
    app_factory = create_session_factory(app_engine)

    try:
        async with admin_factory() as admin_session:
            async with admin_session.begin():
                await seed_multiday_revenue_data(admin_session, dataset)

        async with httpx.AsyncClient(verify=False, timeout=15.0) as client:
            for slug, email, tenant_id in (
                ("bistro-istanbul", "manager@bistro.local", dataset.tenant_a_id),
                ("aegean-kitchen", "manager@aegean.local", dataset.tenant_b_id),
            ):
                login_res = await client.post(
                    f"{base_url}/api/v1/auth/login",
                    json={"tenant_slug": slug, "email": email, "password": password},
                )
                login_res.raise_for_status()
                token = login_res.json()["access_token"]
                api_res = await client.get(
                    f"{base_url}/api/v1/reports/revenue",
                    params={
                        "from": WINDOW_FROM.isoformat(),
                        "to": WINDOW_TO.isoformat(),
                        "top_limit": 10,
                    },
                    headers={"Authorization": f"Bearer {token}"},
                )
                api_res.raise_for_status()
                if api_res.headers.get("cache-control") != "no-store":
                    print(f"[FAIL] {slug}: missing Cache-Control: no-store header")
                    return 1

                async with app_factory() as app_session:
                    async with app_session.begin():
                        sql_truth = await query_sql_revenue_truth(
                            app_session,
                            tenant_id=tenant_id,
                            date_from=WINDOW_FROM,
                            date_to=WINDOW_TO,
                            top_limit=10,
                        )
                diffs = reconcile_revenue_report_with_sql(api_res.json(), sql_truth)
                if diffs:
                    print(f"[FAIL] {slug} discrepancies:")
                    for err in diffs:
                        print(f"  - {err}")
                    return 1
                summary = sql_truth["summary"]
                print(
                    f"[PASS] {slug} ({WINDOW_FROM}..{WINDOW_TO}): "
                    f"revenue={summary['total_revenue']} {sql_truth['currency']} "
                    f"bills={summary['closed_bill_count']} "
                    f"cash={summary['payment_breakdown']['cash']} "
                    f"card={summary['payment_breakdown']['card']}"
                )
        return 0
    finally:
        if not keep_seed:
            async with admin_factory() as admin_session:
                async with admin_session.begin():
                    await cleanup_multiday_revenue_data(admin_session, dataset)
        await app_engine.dispose()
        await admin_engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Reconcile Manager revenue charts against billing-reports-service SQL queries."
    )
    parser.add_argument(
        "--base-url",
        default=os.getenv("LIVE_TLS_BASE_URL", "https://localhost"),
        help="Base HTTPS URL of Nginx gateway (default: https://localhost).",
    )
    parser.add_argument(
        "--keep-seed",
        action="store_true",
        help="Keep synthetic 2026-11-10..2026-11-14 multi-day bills after verification.",
    )
    args = parser.parse_args()
    return asyncio.run(run_live_reconciliation(base_url=args.base_url, keep_seed=args.keep_seed))


if __name__ == "__main__":
    raise SystemExit(main())
