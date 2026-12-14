"""Day 12 PostgreSQL RLS & live API integration tests for Scenario 2 and Revenue Reports.

Verifies `FR-2`, `FR-9`, `NFR-8`, `NFR-11`, `US-4`, and `US-5` across:
- `order-service`, `menu-stock-service`, and `billing-reports-service` running against an isolated
  Alembic-migrated PostgreSQL 16 database under the least-privilege `restaurant_app`
  (`NOSUPERUSER NOBYPASSRLS`) role.
- Scenario 2 Main Flow: closing a table bill (`card`/`cash`), marking orders `paid`, resetting
  table status to `empty`, emitting `table_status_changed` on `tenant:{id}:tables`, and recording
  `BILL_CLOSED` audit logs.
- Scenario 2 Alternative Flow A: rejecting bill close with `409 Conflict` when any unpaid order
  is still `pending`/`preparing` (zero partial side effects), and rejecting empty tables.
- Scenario 2 Alternative Flow B: rejecting non-cashier roles with `403 Forbidden`, isolating
  cross-tenant bill close/receipt/history queries (`404 Not Found`), and preventing concurrent
  double-close (`201` + `409`).
- Manager revenue report (`FR-9`): cent-accurate totals, tax breakdown, cash/card split,
  zero-filled `daily_series`, `top_items`, RBAC, and tenant isolation.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis, IsolatedTestDB
from tests.integration.test_concurrent_stock_and_rls import load_service_modules

from shared.audit import AuditAction, write_audit_log
from shared.models import (
    AuditLog,
    Bill,
    MenuItem,
    Order,
    OrderItem,
    OrderStatus,
    PaymentMethod,
    RestaurantTable,
    TableStatus,
    Tenant,
    User,
    UserRole,
)
from shared.redis_client import tables_channel
from shared.security import create_access_token

ROOT_DIR = Path(__file__).resolve().parents[2]
BILLING_SERVICE_DIR = ROOT_DIR / "services" / "billing-reports-service"
MONEY_QUANT = Decimal("0.01")
ZERO_MONEY = Decimal("0.00")


def load_billing_domain_and_schemas() -> tuple[ModuleType, ModuleType]:
    """Load `billing-reports-service` `app.domain` and `app.schemas` cleanly."""
    for name in [k for k in sys.modules if k == "app" or k.startswith("app.")]:
        sys.modules.pop(name, None)
    service_path = str(BILLING_SERVICE_DIR)
    sys.path.insert(0, service_path)
    try:
        domain_mod = importlib.import_module("app.domain")
        schemas_mod = importlib.import_module("app.schemas")
        return domain_mod, schemas_mod
    finally:
        if sys.path and sys.path[0] == service_path:
            sys.path.pop(0)


def _has_route(app: FastAPI, path: str, method: str) -> bool:
    target_method = method.lower()
    schema_paths = app.openapi().get("paths", {})
    ops = schema_paths.get(path, {})
    if target_method in {m.lower() for m in ops}:
        return True
    upper_method = method.upper()
    return any(
        getattr(route, "path", None) == path
        and upper_method in (getattr(route, "methods", None) or set())
        for route in app.routes
    )


def has_close_bill_route(billing_app: FastAPI) -> bool:
    """Return True once `billing-reports-service` mounts `POST /api/v1/bills/close`."""
    return _has_route(billing_app, "/api/v1/bills/close", "POST")


def has_revenue_report_route(billing_app: FastAPI) -> bool:
    """Return True once `billing-reports-service` mounts `GET /api/v1/reports/revenue`."""
    return _has_route(billing_app, "/api/v1/reports/revenue", "GET")


def has_bill_detail_and_history_routes(billing_app: FastAPI) -> bool:
    """Return True once `GET /api/v1/bills/{bill_id}` and `GET /api/v1/bills/history` exist."""
    return _has_route(billing_app, "/api/v1/bills/{bill_id}", "GET") and _has_route(
        billing_app, "/api/v1/bills/history", "GET"
    )


def _quantize_cent(value: Decimal | str | int) -> Decimal:
    parsed = value if isinstance(value, Decimal) else Decimal(str(value))
    quantized = parsed.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    return ZERO_MONEY if quantized == ZERO_MONEY else quantized


def _parse_utc_date(raw: str | datetime) -> date:
    if isinstance(raw, datetime):
        aware = raw if raw.tzinfo is not None else raw.replace(tzinfo=UTC)
        return aware.astimezone(UTC).date()
    parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    aware = parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    return aware.astimezone(UTC).date()


def assert_revenue_report_matches_closed_bills(
    report_payload: dict[str, Any],
    closed_bills: Sequence[dict[str, Any]],
    *,
    expected_from: date,
    expected_to: date,
    expected_currency: str = "TRY",
) -> None:
    """Assert cent-exact parity between a `FR-9` revenue payload and closed bill records."""
    assert report_payload["from"] == expected_from.isoformat()
    assert report_payload["to"] == expected_to.isoformat()
    assert report_payload["currency"] == expected_currency

    in_range_bills = [
        bill
        for bill in closed_bills
        if expected_from <= _parse_utc_date(bill["closed_at"]) <= expected_to
    ]

    expected_revenue = ZERO_MONEY
    expected_subtotal = ZERO_MONEY
    expected_tax = ZERO_MONEY
    expected_cash = ZERO_MONEY
    expected_card = ZERO_MONEY
    daily_totals: dict[date, tuple[Decimal, int]] = {}
    cursor = expected_from
    while cursor <= expected_to:
        daily_totals[cursor] = (ZERO_MONEY, 0)
        cursor += timedelta(days=1)

    item_agg: dict[str, tuple[str, int, Decimal]] = {}

    for bill in in_range_bills:
        grand = _quantize_cent(bill["grand_total"])
        sub = _quantize_cent(bill["subtotal"])
        tax = _quantize_cent(bill["tax_amount"])
        expected_revenue = _quantize_cent(expected_revenue + grand)
        expected_subtotal = _quantize_cent(expected_subtotal + sub)
        expected_tax = _quantize_cent(expected_tax + tax)

        method = str(bill["payment_method"]).lower()
        if method == PaymentMethod.CASH.value:
            expected_cash = _quantize_cent(expected_cash + grand)
        elif method == PaymentMethod.CARD.value:
            expected_card = _quantize_cent(expected_card + grand)
        else:
            raise AssertionError(f"Unexpected payment_method: {method!r}")

        bill_day = _parse_utc_date(bill["closed_at"])
        day_rev, day_cnt = daily_totals[bill_day]
        daily_totals[bill_day] = (_quantize_cent(day_rev + grand), day_cnt + 1)

        for item in bill.get("items", ()):
            mid = str(item["menu_item_id"])
            qty = int(item["quantity"])
            line_rev = _quantize_cent(item["line_total"])
            if mid in item_agg:
                name, prev_qty, prev_rev = item_agg[mid]
                item_agg[mid] = (name, prev_qty + qty, _quantize_cent(prev_rev + line_rev))
            else:
                item_agg[mid] = (str(item["name"]), qty, line_rev)

    bill_count = len(in_range_bills)
    expected_avg = (
        _quantize_cent(expected_revenue / Decimal(bill_count))
        if bill_count > 0
        else ZERO_MONEY
    )

    summary = report_payload["summary"]
    assert _quantize_cent(summary["total_revenue"]) == expected_revenue
    assert _quantize_cent(summary["total_subtotal"]) == expected_subtotal
    assert _quantize_cent(summary["total_tax"]) == expected_tax
    assert _quantize_cent(expected_subtotal + expected_tax) == _quantize_cent(
        summary["total_revenue"]
    )
    assert summary["closed_bill_count"] == bill_count
    assert _quantize_cent(summary["average_bill_value"]) == expected_avg

    breakdown = summary["payment_breakdown"]
    assert _quantize_cent(breakdown["cash"]) == expected_cash
    assert _quantize_cent(breakdown["card"]) == expected_card
    assert _quantize_cent(expected_cash + expected_card) == _quantize_cent(
        summary["total_revenue"]
    )

    expected_days = sorted(daily_totals.keys())
    series = report_payload["daily_series"]
    assert [point["date"] for point in series] == [d.isoformat() for d in expected_days]
    for point, day in zip(series, expected_days, strict=True):
        day_rev, day_cnt = daily_totals[day]
        assert _quantize_cent(point["revenue"]) == day_rev
        assert point["bill_count"] == day_cnt
        if day_cnt == 0:
            assert point["revenue"] == "0.00"

    series_revenue_sum = sum((Decimal(p["revenue"]) for p in series), ZERO_MONEY)
    assert _quantize_cent(series_revenue_sum) == expected_revenue
    assert sum(int(p["bill_count"]) for p in series) == bill_count

    expected_top = sorted(
        (
            {
                "menu_item_id": mid,
                "name": name,
                "quantity_sold": qty,
                "total_revenue": f"{rev:.2f}",
            }
            for mid, (name, qty, rev) in item_agg.items()
        ),
        key=lambda row: (
            -row["quantity_sold"],
            -Decimal(row["total_revenue"]),
            row["name"].casefold(),
        ),
    )
    actual_top = [
        {
            "menu_item_id": str(row["menu_item_id"]),
            "name": str(row["name"]),
            "quantity_sold": int(row["quantity_sold"]),
            "total_revenue": f"{_quantize_cent(row['total_revenue']):.2f}",
        }
        for row in report_payload["top_items"]
    ]
    assert len(actual_top) == min(len(expected_top), 10)
    assert actual_top == expected_top[: len(actual_top)]


@dataclass(frozen=True, slots=True)
class _TenantActors:
    tenant_id: UUID
    currency: str
    tax_rate: Decimal
    waiter_id: UUID
    chef_id: UUID
    cashier_id: UUID
    manager_id: UUID
    tables: tuple[RestaurantTable, ...]
    items: tuple[MenuItem, ...]


@dataclass(frozen=True, slots=True)
class _SeededContext:
    bistro: _TenantActors
    aegean: _TenantActors


def _auth_headers(
    *,
    user_id: UUID,
    tenant_id: UUID,
    role: UserRole,
    settings: Any,
) -> dict[str, str]:
    token = create_access_token(
        user_id=user_id,
        tenant_id=tenant_id,
        role=role,
        settings=settings,
    )
    return {"Authorization": f"Bearer {token}"}


async def _load_tenant_actors(db: IsolatedTestDB, tenant: Tenant) -> _TenantActors:
    async with db.tenant_session(tenant.id) as session:
        users = (await session.execute(select(User))).scalars().all()
        by_role = {u.role: u for u in users}
        tables = tuple(
            (
                await session.execute(
                    select(RestaurantTable).order_by(RestaurantTable.table_number.asc())
                )
            )
            .scalars()
            .all()
        )
        items = tuple(
            (
                await session.execute(
                    select(MenuItem)
                    .where(MenuItem.is_available.is_(True), MenuItem.stock_qty >= 20)
                    .order_by(MenuItem.name.asc())
                )
            )
            .scalars()
            .all()
        )
    return _TenantActors(
        tenant_id=tenant.id,
        currency=str(tenant.currency),
        tax_rate=tenant.tax_rate,
        waiter_id=by_role[UserRole.WAITER.value].id,
        chef_id=by_role[UserRole.CHEF.value].id,
        cashier_id=by_role[UserRole.CASHIER.value].id,
        manager_id=by_role[UserRole.MANAGER.value].id,
        tables=tables,
        items=items,
    )


async def _load_seeded_context(db: IsolatedTestDB) -> _SeededContext:
    async with db.admin_session_factory() as admin_session:
        tenants = (await admin_session.execute(select(Tenant))).scalars().all()
        by_slug = {tenant.slug: tenant for tenant in tenants}
    return _SeededContext(
        bistro=await _load_tenant_actors(db, by_slug["bistro-istanbul"]),
        aegean=await _load_tenant_actors(db, by_slug["aegean-kitchen"]),
    )


def _build_apps(
    db: IsolatedTestDB,
    fake_redis: InMemoryRedis,
) -> tuple[dict[str, Any], dict[str, FastAPI]]:
    menu_settings_cls, create_menu_app = load_service_modules(
        "menu-stock-service",
        "MenuStockServiceSettings",
    )
    order_settings_cls, create_order_app = load_service_modules(
        "order-service",
        "OrderServiceSettings",
    )
    billing_settings_cls, create_billing_app = load_service_modules(
        "billing-reports-service",
        "BillingReportsServiceSettings",
    )

    menu_settings = menu_settings_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    order_settings = order_settings_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    billing_settings = billing_settings_cls(
        jwt_secret_key=TEST_JWT_SECRET,
    )

    apps = {
        "menu": create_menu_app(
            menu_settings,
            redis_client=fake_redis,
            db_session_factory=db.app_session_factory,
        ),
        "order": create_order_app(
            order_settings,
            redis_client=fake_redis,
            db_session_factory=db.app_session_factory,
        ),
        "billing": create_billing_app(
            billing_settings,
            redis_client=fake_redis,
            db_engine=db.app_engine,
            db_session_factory=db.app_session_factory,
        ),
    }
    settings = {
        "menu": menu_settings,
        "order": order_settings,
        "billing": billing_settings,
    }
    return settings, apps


async def _place_waiter_order(
    order_client: AsyncClient,
    *,
    headers: dict[str, str],
    table_id: UUID,
    items: Sequence[tuple[UUID, int]],
) -> dict[str, Any]:
    res = await order_client.post(
        "/api/v1/orders",
        headers={**headers, "Idempotency-Key": str(uuid4())},
        json={
            "table_id": str(table_id),
            "items": [{"menu_item_id": str(mid), "quantity": qty} for mid, qty in items],
        },
    )
    assert res.status_code == 201, res.text
    return res.json()


async def _mark_order_ready(
    order_client: AsyncClient,
    *,
    chef_headers: dict[str, str],
    order_id: str | UUID,
) -> dict[str, Any]:
    res = await order_client.patch(
        f"/api/v1/orders/{order_id}/ready",
        headers=chef_headers,
    )
    assert res.status_code == 200, res.text
    return res.json()


async def _mark_order_delivered(
    order_client: AsyncClient,
    *,
    waiter_headers: dict[str, str],
    order_id: str | UUID,
) -> dict[str, Any]:
    res = await order_client.patch(
        f"/api/v1/orders/{order_id}/delivered",
        headers=waiter_headers,
    )
    assert res.status_code == 200, res.text
    return res.json()


@pytest.mark.asyncio
async def test_scenario2_order_to_check_preview_rls_and_revenue_consistency_in_postgres(
    seeded_isolated_db: IsolatedTestDB,
    fake_redis: InMemoryRedis,
) -> None:
    """Exercise Scenario 2 end-to-end across Order, Preview, RLS Bill persistence, Audit & FR-9."""
    ctx = await _load_seeded_context(seeded_isolated_db)
    settings, apps = _build_apps(seeded_isolated_db, fake_redis)
    domain_mod, schemas_mod = load_billing_domain_and_schemas()

    bistro_waiter_h = _auth_headers(
        user_id=ctx.bistro.waiter_id,
        tenant_id=ctx.bistro.tenant_id,
        role=UserRole.WAITER,
        settings=settings["order"],
    )
    bistro_chef_h = _auth_headers(
        user_id=ctx.bistro.chef_id,
        tenant_id=ctx.bistro.tenant_id,
        role=UserRole.CHEF,
        settings=settings["order"],
    )
    bistro_cashier_h = _auth_headers(
        user_id=ctx.bistro.cashier_id,
        tenant_id=ctx.bistro.tenant_id,
        role=UserRole.CASHIER,
        settings=settings["billing"],
    )
    bistro_mgr_h = _auth_headers(
        user_id=ctx.bistro.manager_id,
        tenant_id=ctx.bistro.tenant_id,
        role=UserRole.MANAGER,
        settings=settings["menu"],
    )
    aegean_waiter_h = _auth_headers(
        user_id=ctx.aegean.waiter_id,
        tenant_id=ctx.aegean.tenant_id,
        role=UserRole.WAITER,
        settings=settings["order"],
    )
    aegean_chef_h = _auth_headers(
        user_id=ctx.aegean.chef_id,
        tenant_id=ctx.aegean.tenant_id,
        role=UserRole.CHEF,
        settings=settings["order"],
    )
    aegean_mgr_h = _auth_headers(
        user_id=ctx.aegean.manager_id,
        tenant_id=ctx.aegean.tenant_id,
        role=UserRole.MANAGER,
        settings=settings["menu"],
    )

    table_5 = ctx.bistro.tables[4]
    table_2 = ctx.bistro.tables[1]
    aegean_table_1 = ctx.aegean.tables[0]
    item_a, item_b = ctx.bistro.items[0], ctx.bistro.items[1]
    aegean_item = ctx.aegean.items[0]

    async with (
        AsyncClient(
            transport=ASGITransport(app=apps["menu"]),
            base_url="http://menu-test",
        ) as menu_client,
        AsyncClient(
            transport=ASGITransport(app=apps["order"]),
            base_url="http://order-test",
        ) as order_client,
        AsyncClient(
            transport=ASGITransport(app=apps["billing"]),
            base_url="http://billing-test",
        ) as billing_client,
    ):
        qr_res = await menu_client.get(
            f"/api/v1/tables/{table_5.id}/qr-token",
            headers=bistro_mgr_h,
        )
        assert qr_res.status_code == 200, qr_res.text
        qr_token = qr_res.json()["qr_token"]

        order_waiter = await _place_waiter_order(
            order_client,
            headers=bistro_waiter_h,
            table_id=table_5.id,
            items=[(item_a.id, 2)],
        )
        qr_order_res = await order_client.post(
            f"/api/v1/qr/{qr_token}/orders",
            headers={"X-Real-IP": "198.51.100.10", "Idempotency-Key": str(uuid4())},
            json={"items": [{"menu_item_id": str(item_b.id), "quantity": 1}]},
        )
        assert qr_order_res.status_code == 201, qr_order_res.text
        order_qr = qr_order_res.json()

        order_cancelled = await _place_waiter_order(
            order_client,
            headers=bistro_waiter_h,
            table_id=table_5.id,
            items=[(item_a.id, 1)],
        )
        cancel_res = await order_client.patch(
            f"/api/v1/orders/{order_cancelled['order_id']}/cancel",
            headers=bistro_waiter_h,
            json={"reason": "Customer changed mind"},
        )
        assert cancel_res.status_code == 200, cancel_res.text

        await _mark_order_ready(
            order_client,
            chef_headers=bistro_chef_h,
            order_id=order_waiter["order_id"],
        )
        prep_res = await order_client.patch(
            f"/api/v1/orders/{order_qr['order_id']}/preparing",
            headers=bistro_chef_h,
        )
        assert prep_res.status_code == 200, prep_res.text

        # Alt Flow A check in preview & active list while order_qr is still preparing
        blocked_preview = await billing_client.get(
            f"/api/v1/bills/table/{table_5.id}",
            headers=bistro_cashier_h,
        )
        assert blocked_preview.status_code == 200, blocked_preview.text
        blocked_json = blocked_preview.json()
        assert blocked_json["can_close"] is False
        assert len(blocked_json["blocking_orders"]) == 1
        assert blocked_json["blocking_orders"][0]["order_id"] == order_qr["order_id"]
        assert blocked_json["blocking_orders"][0]["status"] == "preparing"
        assert {o["order_id"] for o in blocked_json["orders"]} == {
            order_waiter["order_id"],
            order_qr["order_id"],
        }

        active_res = await billing_client.get(
            "/api/v1/bills/active",
            headers=bistro_cashier_h,
        )
        assert active_res.status_code == 200
        active_t5 = next(
            row for row in active_res.json()["tables"] if row["table_id"] == str(table_5.id)
        )
        assert active_t5["can_close"] is False
        assert active_t5["unready_order_count"] == 1
        assert active_t5["open_order_count"] == 2

        with pytest.raises(domain_mod.UnreadyOrdersBlockingCloseError):
            calc = domain_mod.calculate_table_bill(
                [
                    domain_mod.OrderSnapshot(
                        order_id=UUID(order_waiter["order_id"]),
                        source=order_waiter["source"],
                        status=OrderStatus.READY,
                        created_at=datetime.fromisoformat(order_waiter["created_at"]),
                    ),
                    domain_mod.OrderSnapshot(
                        order_id=UUID(order_qr["order_id"]),
                        source=order_qr["source"],
                        status=OrderStatus.PREPARING,
                        created_at=datetime.fromisoformat(order_qr["created_at"]),
                    ),
                ],
                tax_rate=ctx.bistro.tax_rate,
                currency=ctx.bistro.currency,
            )
            domain_mod.assert_bill_closable(calc)

        # Chef marks QR order ready & Waiter marks waiter order delivered -> closable
        await _mark_order_ready(
            order_client,
            chef_headers=bistro_chef_h,
            order_id=order_qr["order_id"],
        )
        await _mark_order_delivered(
            order_client,
            waiter_headers=bistro_waiter_h,
            order_id=order_waiter["order_id"],
        )

        ready_preview = await billing_client.get(
            f"/api/v1/bills/table/{table_5.id}",
            headers=bistro_cashier_h,
        )
        assert ready_preview.status_code == 200
        preview_t5 = ready_preview.json()
        assert preview_t5["can_close"] is True
        assert preview_t5["blocking_orders"] == []

        active_ready_res = await billing_client.get(
            "/api/v1/bills/active",
            headers=bistro_cashier_h,
        )
        assert active_ready_res.status_code == 200
        active_t5_ready = next(
            row for row in active_ready_res.json()["tables"] if row["table_id"] == str(table_5.id)
        )
        assert active_t5_ready["can_close"] is True
        assert Decimal(active_t5_ready["subtotal"]) == Decimal(preview_t5["subtotal"])
        assert Decimal(active_t5_ready["tax_amount"]) == Decimal(preview_t5["tax_amount"])
        assert Decimal(active_t5_ready["grand_total"]) == Decimal(preview_t5["grand_total"])

        # Table 2 (Bistro) and Table 1 (Aegean) orders for multi-day & multi-tenant FR-9 checks
        order_t2 = await _place_waiter_order(
            order_client,
            headers=bistro_waiter_h,
            table_id=table_2.id,
            items=[(item_b.id, 3)],
        )
        await _mark_order_ready(
            order_client,
            chef_headers=bistro_chef_h,
            order_id=order_t2["order_id"],
        )

        order_aegean = await _place_waiter_order(
            order_client,
            headers=aegean_waiter_h,
            table_id=aegean_table_1.id,
            items=[(aegean_item.id, 2)],
        )
        await _mark_order_ready(
            order_client,
            chef_headers=aegean_chef_h,
            order_id=order_aegean["order_id"],
        )

        preview_t2 = (
            await billing_client.get(f"/api/v1/bills/table/{table_2.id}", headers=bistro_cashier_h)
        ).json()

        # Persist closed bills + audit logs under least-privilege restaurant_app RLS
        now_utc = datetime.now(UTC).replace(microsecond=0)
        two_days_ago_utc = now_utc - timedelta(days=2)

        async with seeded_isolated_db.tenant_session(ctx.bistro.tenant_id) as session_a:
            bill_t5_id = uuid4()
            bill_t5 = Bill(
                id=bill_t5_id,
                tenant_id=ctx.bistro.tenant_id,
                table_id=table_5.id,
                cashier_user_id=ctx.bistro.cashier_id,
                payment_method=PaymentMethod.CARD.value,
                subtotal=Decimal(preview_t5["subtotal"]),
                tax_rate=ctx.bistro.tax_rate,
                tax_amount=Decimal(preview_t5["tax_amount"]),
                grand_total=Decimal(preview_t5["grand_total"]),
                currency=ctx.bistro.currency,
                closed_at=now_utc,
            )
            bill_t2_id = uuid4()
            bill_t2 = Bill(
                id=bill_t2_id,
                tenant_id=ctx.bistro.tenant_id,
                table_id=table_2.id,
                cashier_user_id=ctx.bistro.cashier_id,
                payment_method=PaymentMethod.CASH.value,
                subtotal=Decimal(preview_t2["subtotal"]),
                tax_rate=ctx.bistro.tax_rate,
                tax_amount=Decimal(preview_t2["tax_amount"]),
                grand_total=Decimal(preview_t2["grand_total"]),
                currency=ctx.bistro.currency,
                closed_at=two_days_ago_utc,
            )
            session_a.add_all([bill_t5, bill_t2])
            await session_a.flush()

            t5_orders = (
                await session_a.execute(
                    select(Order).where(
                        Order.id.in_([UUID(order_waiter["order_id"]), UUID(order_qr["order_id"])])
                    )
                )
            ).scalars().all()
            for o in t5_orders:
                o.status = OrderStatus.PAID.value
                o.bill_id = bill_t5_id

            t2_order = (
                await session_a.execute(select(Order).where(Order.id == UUID(order_t2["order_id"])))
            ).scalar_one()
            t2_order.status = OrderStatus.PAID.value
            t2_order.bill_id = bill_t2_id

            for tbl_id in (table_5.id, table_2.id):
                tbl = (
                    await session_a.execute(
                        select(RestaurantTable).where(RestaurantTable.id == tbl_id)
                    )
                ).scalar_one()
                tbl.status = TableStatus.EMPTY.value

            await write_audit_log(
                session_a,
                tenant_id=ctx.bistro.tenant_id,
                user_id=ctx.bistro.cashier_id,
                action=AuditAction.BILL_CLOSED,
                entity_type="bill",
                entity_id=bill_t5_id,
                metadata={"table_id": str(table_5.id), "grand_total": preview_t5["grand_total"]},
            )
            await write_audit_log(
                session_a,
                tenant_id=ctx.bistro.tenant_id,
                user_id=ctx.bistro.cashier_id,
                action=AuditAction.BILL_CLOSED,
                entity_type="bill",
                entity_id=bill_t2_id,
                metadata={"table_id": str(table_2.id), "grand_total": preview_t2["grand_total"]},
            )

        async with seeded_isolated_db.tenant_session(ctx.aegean.tenant_id) as session_b:
            bill_b_id = uuid4()
            aegean_sub = _quantize_cent(aegean_item.price * 2)
            aegean_tax = _quantize_cent(aegean_sub * ctx.aegean.tax_rate)
            aegean_grand = _quantize_cent(aegean_sub + aegean_tax)
            session_b.add(
                Bill(
                    id=bill_b_id,
                    tenant_id=ctx.aegean.tenant_id,
                    table_id=aegean_table_1.id,
                    cashier_user_id=ctx.aegean.cashier_id,
                    payment_method=PaymentMethod.CARD.value,
                    subtotal=aegean_sub,
                    tax_rate=ctx.aegean.tax_rate,
                    tax_amount=aegean_tax,
                    grand_total=aegean_grand,
                    currency=ctx.aegean.currency,
                    closed_at=now_utc,
                )
            )
            await session_b.flush()
            aegean_ord = (
                await session_b.execute(
                    select(Order).where(Order.id == UUID(order_aegean["order_id"]))
                )
            ).scalar_one()
            aegean_ord.status = OrderStatus.PAID.value
            aegean_ord.bill_id = bill_b_id
            await write_audit_log(
                session_b,
                tenant_id=ctx.aegean.tenant_id,
                user_id=ctx.aegean.cashier_id,
                action=AuditAction.BILL_CLOSED,
                entity_type="bill",
                entity_id=bill_b_id,
                metadata={"table_id": str(aegean_table_1.id), "grand_total": f"{aegean_grand:.2f}"},
            )

        # Closed tables disappear from /bills/active & show empty preview
        active_after = (
            await billing_client.get("/api/v1/bills/active", headers=bistro_cashier_h)
        ).json()["tables"]
        assert active_after == []

        closed_preview = (
            await billing_client.get(f"/api/v1/bills/table/{table_5.id}", headers=bistro_cashier_h)
        ).json()
        assert closed_preview["can_close"] is False
        assert closed_preview["orders"] == []
        assert closed_preview["grand_total"] == "0.00"

        # Audit log RLS isolation: Bistro Manager sees 2 BILL_CLOSED, Aegean Manager sees 1
        bistro_audit_res = await menu_client.get(
            "/api/v1/audit-logs?action=BILL_CLOSED",
            headers=bistro_mgr_h,
        )
        assert bistro_audit_res.status_code == 200, bistro_audit_res.text
        bistro_audit_ids = {row["entity_id"] for row in bistro_audit_res.json()["items"]}
        assert bistro_audit_ids == {str(bill_t5_id), str(bill_t2_id)}

        aegean_audit_res = await menu_client.get(
            "/api/v1/audit-logs?action=BILL_CLOSED",
            headers=aegean_mgr_h,
        )
        assert aegean_audit_res.status_code == 200, aegean_audit_res.text
        aegean_audit_ids = {row["entity_id"] for row in aegean_audit_res.json()["items"]}
        assert aegean_audit_ids == {str(bill_b_id)}

    # Revenue consistency verification across Bistro's RLS-filtered closed bills
    date_from = two_days_ago_utc.date() - timedelta(days=1)
    date_to = now_utc.date()

    async with seeded_isolated_db.tenant_session(ctx.bistro.tenant_id) as rls_session:
        db_bills = (
            await rls_session.execute(select(Bill).order_by(Bill.closed_at.asc()))
        ).scalars().all()
        assert {b.id for b in db_bills} == {bill_t2_id, bill_t5_id}

        paid_rows = (
            await rls_session.execute(
                select(OrderItem, Order.bill_id)
                .join(Order, OrderItem.order_id == Order.id)
                .where(Order.bill_id.in_([b.id for b in db_bills]))
            )
        ).all()

    bill_records = [
        domain_mod.ClosedBillRecord(
            bill_id=b.id,
            payment_method=PaymentMethod(b.payment_method),
            subtotal=b.subtotal,
            tax_amount=b.tax_amount,
            grand_total=b.grand_total,
            closed_at=b.closed_at,
        )
        for b in db_bills
    ]
    sold_records = [
        domain_mod.SoldItemRecord(
            menu_item_id=oi.menu_item_id,
            name=oi.item_name,
            quantity=oi.quantity,
            line_total=oi.line_total,
        )
        for oi, _ in paid_rows
    ]
    calc_report = domain_mod.calculate_revenue_report(
        bill_records,
        sold_records,
        date_from=date_from,
        date_to=date_to,
        currency=ctx.bistro.currency,
    )
    report_payload = schemas_mod.to_revenue_report_response(calc_report).model_dump(by_alias=True)

    items_by_bill: dict[UUID, list[dict[str, Any]]] = {}
    for oi, bid in paid_rows:
        assert bid is not None
        items_by_bill.setdefault(bid, []).append(
            {
                "menu_item_id": str(oi.menu_item_id),
                "name": oi.item_name,
                "quantity": oi.quantity,
                "line_total": f"{oi.line_total:.2f}",
            }
        )
    expected_closed_bills = [
        {
            "bill_id": str(b.id),
            "payment_method": b.payment_method,
            "subtotal": f"{b.subtotal:.2f}",
            "tax_amount": f"{b.tax_amount:.2f}",
            "grand_total": f"{b.grand_total:.2f}",
            "closed_at": b.closed_at,
            "items": items_by_bill.get(b.id, []),
        }
        for b in db_bills
    ]
    assert_revenue_report_matches_closed_bills(
        report_payload,
        expected_closed_bills,
        expected_from=date_from,
        expected_to=date_to,
        expected_currency=ctx.bistro.currency,
    )


@pytest.mark.asyncio
async def test_scenario2_main_flow_close_bill_audit_and_events_api(
    seeded_isolated_db: IsolatedTestDB,
    fake_redis: InMemoryRedis,
) -> None:
    """Verify Scenario 2 Main Flow via live `POST /api/v1/bills/close` API."""
    ctx = await _load_seeded_context(seeded_isolated_db)
    settings, apps = _build_apps(seeded_isolated_db, fake_redis)
    if not has_close_bill_route(apps["billing"]):
        pytest.skip("billing-reports-service POST /api/v1/bills/close not yet merged onto dev.")

    bistro_waiter_h = _auth_headers(
        user_id=ctx.bistro.waiter_id,
        tenant_id=ctx.bistro.tenant_id,
        role=UserRole.WAITER,
        settings=settings["order"],
    )
    bistro_chef_h = _auth_headers(
        user_id=ctx.bistro.chef_id,
        tenant_id=ctx.bistro.tenant_id,
        role=UserRole.CHEF,
        settings=settings["order"],
    )
    bistro_cashier_h = _auth_headers(
        user_id=ctx.bistro.cashier_id,
        tenant_id=ctx.bistro.tenant_id,
        role=UserRole.CASHIER,
        settings=settings["billing"],
    )
    bistro_mgr_h = _auth_headers(
        user_id=ctx.bistro.manager_id,
        tenant_id=ctx.bistro.tenant_id,
        role=UserRole.MANAGER,
        settings=settings["menu"],
    )
    aegean_cashier_h = _auth_headers(
        user_id=ctx.aegean.cashier_id,
        tenant_id=ctx.aegean.tenant_id,
        role=UserRole.CASHIER,
        settings=settings["billing"],
    )
    aegean_mgr_h = _auth_headers(
        user_id=ctx.aegean.manager_id,
        tenant_id=ctx.aegean.tenant_id,
        role=UserRole.MANAGER,
        settings=settings["menu"],
    )

    table_3 = ctx.bistro.tables[2]
    item_1, item_2 = ctx.bistro.items[0], ctx.bistro.items[1]

    async with (
        AsyncClient(
            transport=ASGITransport(app=apps["menu"]),
            base_url="http://menu-test",
        ) as menu_client,
        AsyncClient(
            transport=ASGITransport(app=apps["order"]),
            base_url="http://order-test",
        ) as order_client,
        AsyncClient(
            transport=ASGITransport(app=apps["billing"]),
            base_url="http://billing-test",
        ) as billing_client,
    ):
        qr_token = (
            await menu_client.get(
                f"/api/v1/tables/{table_3.id}/qr-token",
                headers=bistro_mgr_h,
            )
        ).json()["qr_token"]

        o1 = await _place_waiter_order(
            order_client,
            headers=bistro_waiter_h,
            table_id=table_3.id,
            items=[(item_1.id, 2)],
        )
        o2_res = await order_client.post(
            f"/api/v1/qr/{qr_token}/orders",
            headers={"X-Real-IP": "198.51.100.11", "Idempotency-Key": str(uuid4())},
            json={"items": [{"menu_item_id": str(item_2.id), "quantity": 1}]},
        )
        assert o2_res.status_code == 201, o2_res.text
        o2 = o2_res.json()

        o3_cancelled = await _place_waiter_order(
            order_client,
            headers=bistro_waiter_h,
            table_id=table_3.id,
            items=[(item_1.id, 1)],
        )
        assert (
            await order_client.patch(
                f"/api/v1/orders/{o3_cancelled['order_id']}/cancel",
                headers=bistro_waiter_h,
                json={"reason": "Entered by mistake"},
            )
        ).status_code == 200

        await _mark_order_ready(
            order_client,
            chef_headers=bistro_chef_h,
            order_id=o1["order_id"],
        )
        await _mark_order_delivered(
            order_client,
            waiter_headers=bistro_waiter_h,
            order_id=o1["order_id"],
        )
        await _mark_order_ready(
            order_client,
            chef_headers=bistro_chef_h,
            order_id=o2["order_id"],
        )

        preview = (
            await billing_client.get(f"/api/v1/bills/table/{table_3.id}", headers=bistro_cashier_h)
        ).json()
        assert preview["can_close"] is True

        fake_redis.published.clear()
        close_res = await billing_client.post(
            "/api/v1/bills/close",
            headers=bistro_cashier_h,
            json={"table_id": str(table_3.id), "payment_method": "card"},
        )
        assert close_res.status_code == 201, close_res.text
        receipt = close_res.json()

        assert receipt["tenant_id"] == str(ctx.bistro.tenant_id)
        assert receipt["table_id"] == str(table_3.id)
        assert receipt["table_number"] == table_3.table_number
        assert receipt["table_name"] == table_3.name
        assert receipt["cashier_user_id"] == str(ctx.bistro.cashier_id)
        assert receipt["payment_method"] == "card"
        assert receipt["subtotal"] == preview["subtotal"]
        assert receipt["tax_rate"] == preview["tax_rate"]
        assert receipt["tax_amount"] == preview["tax_amount"]
        assert receipt["grand_total"] == preview["grand_total"]
        assert receipt["currency"] == preview["currency"]
        assert receipt["items"] == preview["items"]
        assert set(receipt["closed_order_ids"]) == {o1["order_id"], o2["order_id"]}
        assert o3_cancelled["order_id"] not in receipt["closed_order_ids"]

        # Verify DB persistence under RLS
        bill_uuid = UUID(receipt["bill_id"])
        async with seeded_isolated_db.tenant_session(ctx.bistro.tenant_id) as verify_session:
            table_row = (
                await verify_session.execute(
                    select(RestaurantTable).where(RestaurantTable.id == table_3.id)
                )
            ).scalar_one()
            assert table_row.status == TableStatus.EMPTY.value

            orders = (
                await verify_session.execute(
                    select(Order).where(
                        Order.id.in_(
                            [
                                UUID(o1["order_id"]),
                                UUID(o2["order_id"]),
                                UUID(o3_cancelled["order_id"]),
                            ]
                        )
                    )
                )
            ).scalars().all()
            by_id = {o.id: o for o in orders}
            assert by_id[UUID(o1["order_id"])].status == OrderStatus.PAID.value
            assert by_id[UUID(o1["order_id"])].bill_id == bill_uuid
            assert by_id[UUID(o2["order_id"])].status == OrderStatus.PAID.value
            assert by_id[UUID(o2["order_id"])].bill_id == bill_uuid
            assert by_id[UUID(o3_cancelled["order_id"])].status == OrderStatus.CANCELLED.value
            assert by_id[UUID(o3_cancelled["order_id"])].bill_id is None

        # Verify table_status_changed Redis event on tenant:{id}:tables
        expected_channel = tables_channel(ctx.bistro.tenant_id)
        table_events = [
            json.loads(payload)
            for channel, payload in fake_redis.published
            if channel == expected_channel
        ]
        assert any(
            ev.get("event") == "table_status_changed"
            and ev.get("table_id") == str(table_3.id)
            and ev.get("status") == TableStatus.EMPTY.value
            for ev in table_events
        ), f"Missing empty table_status_changed event in {table_events}"

        # Verify BILL_CLOSED audit log via menu-stock-service + RLS isolation
        bistro_audits = (
            await menu_client.get(
                "/api/v1/audit-logs?action=BILL_CLOSED",
                headers=bistro_mgr_h,
            )
        ).json()["items"]
        matching_audit = next(
            (a for a in bistro_audits if a["entity_id"] == receipt["bill_id"]),
            None,
        )
        assert matching_audit is not None
        assert matching_audit["user_id"] == str(ctx.bistro.cashier_id)

        aegean_audits = (
            await menu_client.get(
                "/api/v1/audit-logs?action=BILL_CLOSED",
                headers=aegean_mgr_h,
            )
        ).json()["items"]
        assert all(a["entity_id"] != receipt["bill_id"] for a in aegean_audits)

        if has_bill_detail_and_history_routes(apps["billing"]):
            for allowed_h in (bistro_cashier_h, bistro_mgr_h):
                detail_res = await billing_client.get(
                    f"/api/v1/bills/{receipt['bill_id']}",
                    headers=allowed_h,
                )
                assert detail_res.status_code == 200, detail_res.text
                assert detail_res.json() == receipt

            assert (
                await billing_client.get(
                    f"/api/v1/bills/{receipt['bill_id']}",
                    headers=bistro_waiter_h,
                )
            ).status_code == 403
            assert (
                await billing_client.get(
                    f"/api/v1/bills/{receipt['bill_id']}",
                    headers=aegean_cashier_h,
                )
            ).status_code == 404
            assert (
                await billing_client.get(
                    f"/api/v1/bills/{receipt['bill_id']}",
                    headers=aegean_mgr_h,
                )
            ).status_code == 404

            bill_day = _parse_utc_date(receipt["closed_at"]).isoformat()
            hist_bistro = await billing_client.get(
                f"/api/v1/bills/history?from={bill_day}&to={bill_day}",
                headers=bistro_cashier_h,
            )
            assert hist_bistro.status_code == 200
            assert any(i["bill_id"] == receipt["bill_id"] for i in hist_bistro.json()["items"])

            hist_aegean = await billing_client.get(
                f"/api/v1/bills/history?from={bill_day}&to={bill_day}",
                headers=aegean_cashier_h,
            )
            assert hist_aegean.status_code == 200
            assert all(i["bill_id"] != receipt["bill_id"] for i in hist_aegean.json()["items"])


@pytest.mark.asyncio
async def test_scenario2_alt_flow_a_unready_orders_and_no_open_orders_api(
    seeded_isolated_db: IsolatedTestDB,
    fake_redis: InMemoryRedis,
) -> None:
    """Verify Scenario 2 Alt Flow A (`409` on pending/preparing orders & on empty tables)."""
    ctx = await _load_seeded_context(seeded_isolated_db)
    settings, apps = _build_apps(seeded_isolated_db, fake_redis)
    if not has_close_bill_route(apps["billing"]):
        pytest.skip("billing-reports-service POST /api/v1/bills/close not yet merged onto dev.")

    bistro_waiter_h = _auth_headers(
        user_id=ctx.bistro.waiter_id,
        tenant_id=ctx.bistro.tenant_id,
        role=UserRole.WAITER,
        settings=settings["order"],
    )
    bistro_chef_h = _auth_headers(
        user_id=ctx.bistro.chef_id,
        tenant_id=ctx.bistro.tenant_id,
        role=UserRole.CHEF,
        settings=settings["order"],
    )
    bistro_cashier_h = _auth_headers(
        user_id=ctx.bistro.cashier_id,
        tenant_id=ctx.bistro.tenant_id,
        role=UserRole.CASHIER,
        settings=settings["billing"],
    )

    table_4 = ctx.bistro.tables[3]
    item_1, item_2 = ctx.bistro.items[0], ctx.bistro.items[1]

    async with (
        AsyncClient(
            transport=ASGITransport(app=apps["order"]),
            base_url="http://order-test",
        ) as order_client,
        AsyncClient(
            transport=ASGITransport(app=apps["billing"]),
            base_url="http://billing-test",
        ) as billing_client,
    ):
        o1 = await _place_waiter_order(
            order_client,
            headers=bistro_waiter_h,
            table_id=table_4.id,
            items=[(item_1.id, 1)],
        )
        o2 = await _place_waiter_order(
            order_client,
            headers=bistro_waiter_h,
            table_id=table_4.id,
            items=[(item_2.id, 1)],
        )
        await _mark_order_ready(
            order_client,
            chef_headers=bistro_chef_h,
            order_id=o1["order_id"],
        )

        # Blocked by `pending` order o2
        fake_redis.published.clear()
        res_pending = await billing_client.post(
            "/api/v1/bills/close",
            headers=bistro_cashier_h,
            json={"table_id": str(table_4.id), "payment_method": "cash"},
        )
        assert res_pending.status_code == 409, res_pending.text
        body_pending = res_pending.json()
        assert "Ready or Delivered" in body_pending["detail"]
        assert body_pending["blocking_order_ids"] == [o2["order_id"]]
        assert len(body_pending["blocking_orders"]) == 1
        assert body_pending["blocking_orders"][0]["order_id"] == o2["order_id"]
        assert body_pending["blocking_orders"][0]["status"] == "pending"

        # Transition o2 to `preparing` -> still blocked with `status == "preparing"`
        assert (
            await order_client.patch(
                f"/api/v1/orders/{o2['order_id']}/preparing",
                headers=bistro_chef_h,
            )
        ).status_code == 200

        res_preparing = await billing_client.post(
            "/api/v1/bills/close",
            headers=bistro_cashier_h,
            json={"table_id": str(table_4.id), "payment_method": "cash"},
        )
        assert res_preparing.status_code == 409, res_preparing.text
        body_prep = res_preparing.json()
        assert body_prep["blocking_order_ids"] == [o2["order_id"]]
        assert body_prep["blocking_orders"][0]["status"] == "preparing"

        # Zero partial side effects after blocked close attempts
        assert all(
            json.loads(payload).get("event") != "table_status_changed"
            for _, payload in fake_redis.published
        )
        async with seeded_isolated_db.tenant_session(ctx.bistro.tenant_id) as verify_session:
            bills_t4 = (
                await verify_session.execute(select(Bill).where(Bill.table_id == table_4.id))
            ).scalars().all()
            assert bills_t4 == []

            tbl4 = (
                await verify_session.execute(
                    select(RestaurantTable).where(RestaurantTable.id == table_4.id)
                )
            ).scalar_one()
            assert tbl4.status != TableStatus.EMPTY.value

            o1_row = (
                await verify_session.execute(select(Order).where(Order.id == UUID(o1["order_id"])))
            ).scalar_one()
            o2_row = (
                await verify_session.execute(select(Order).where(Order.id == UUID(o2["order_id"])))
            ).scalar_one()
            assert o1_row.status == OrderStatus.READY.value
            assert o2_row.status == OrderStatus.PREPARING.value

            audit_rows = (
                await verify_session.execute(
                    select(AuditLog).where(AuditLog.action == AuditAction.BILL_CLOSED.value)
                )
            ).scalars().all()
            assert audit_rows == []

        # Mark o2 ready -> retry succeeds -> closing empty table again yields 409
        await _mark_order_ready(
            order_client,
            chef_headers=bistro_chef_h,
            order_id=o2["order_id"],
        )
        close_ok = await billing_client.post(
            "/api/v1/bills/close",
            headers=bistro_cashier_h,
            json={"table_id": str(table_4.id), "payment_method": "cash"},
        )
        assert close_ok.status_code == 201, close_ok.text

        close_empty = await billing_client.post(
            "/api/v1/bills/close",
            headers=bistro_cashier_h,
            json={"table_id": str(table_4.id), "payment_method": "cash"},
        )
        assert close_empty.status_code == 409, close_empty.text


@pytest.mark.asyncio
async def test_scenario2_alt_flow_b_rbac_and_cross_tenant_isolation_api(
    seeded_isolated_db: IsolatedTestDB,
    fake_redis: InMemoryRedis,
) -> None:
    """Verify Scenario 2 Alt Flow B (Cashier-only close & cross-tenant 404 isolation)."""
    ctx = await _load_seeded_context(seeded_isolated_db)
    settings, apps = _build_apps(seeded_isolated_db, fake_redis)
    if not has_close_bill_route(apps["billing"]):
        pytest.skip("billing-reports-service POST /api/v1/bills/close not yet merged onto dev.")

    bistro_waiter_h = _auth_headers(
        user_id=ctx.bistro.waiter_id,
        tenant_id=ctx.bistro.tenant_id,
        role=UserRole.WAITER,
        settings=settings["billing"],
    )
    bistro_chef_h = _auth_headers(
        user_id=ctx.bistro.chef_id,
        tenant_id=ctx.bistro.tenant_id,
        role=UserRole.CHEF,
        settings=settings["billing"],
    )
    bistro_mgr_h = _auth_headers(
        user_id=ctx.bistro.manager_id,
        tenant_id=ctx.bistro.tenant_id,
        role=UserRole.MANAGER,
        settings=settings["billing"],
    )
    bistro_cashier_h = _auth_headers(
        user_id=ctx.bistro.cashier_id,
        tenant_id=ctx.bistro.tenant_id,
        role=UserRole.CASHIER,
        settings=settings["billing"],
    )
    aegean_cashier_h = _auth_headers(
        user_id=ctx.aegean.cashier_id,
        tenant_id=ctx.aegean.tenant_id,
        role=UserRole.CASHIER,
        settings=settings["billing"],
    )

    table_6 = ctx.bistro.tables[5]
    item_1 = ctx.bistro.items[0]

    async with (
        AsyncClient(
            transport=ASGITransport(app=apps["order"]),
            base_url="http://order-test",
        ) as order_client,
        AsyncClient(
            transport=ASGITransport(app=apps["billing"]),
            base_url="http://billing-test",
        ) as billing_client,
    ):
        order_6 = await _place_waiter_order(
            order_client,
            headers=bistro_waiter_h,
            table_id=table_6.id,
            items=[(item_1.id, 1)],
        )
        await _mark_order_ready(
            order_client,
            chef_headers=bistro_chef_h,
            order_id=order_6["order_id"],
        )

        # Waiter, Chef, Manager rejected with 403 Forbidden
        for role_headers in (bistro_waiter_h, bistro_chef_h, bistro_mgr_h):
            denied = await billing_client.post(
                "/api/v1/bills/close",
                headers=role_headers,
                json={"table_id": str(table_6.id), "payment_method": "card"},
            )
            assert denied.status_code == 403, denied.text
            assert "cashier" in denied.json()["detail"].lower()

        # Cross-tenant Aegean Cashier cannot close Bistro Table 6
        cross_tenant = await billing_client.post(
            "/api/v1/bills/close",
            headers=aegean_cashier_h,
            json={"table_id": str(table_6.id), "payment_method": "card"},
        )
        assert cross_tenant.status_code == 404, cross_tenant.text

        # Bistro order & table untouched; Bistro Cashier succeeds
        async with seeded_isolated_db.tenant_session(ctx.bistro.tenant_id) as check_session:
            order_row = (
                await check_session.execute(
                    select(Order).where(Order.id == UUID(order_6["order_id"]))
                )
            ).scalar_one()
            assert order_row.status == OrderStatus.READY.value

        ok_res = await billing_client.post(
            "/api/v1/bills/close",
            headers=bistro_cashier_h,
            json={"table_id": str(table_6.id), "payment_method": "card"},
        )
        assert ok_res.status_code == 201, ok_res.text


@pytest.mark.asyncio
async def test_scenario2_concurrent_double_close_single_winner_api(
    seeded_isolated_db: IsolatedTestDB,
    fake_redis: InMemoryRedis,
) -> None:
    """Two simultaneous close-bill requests on the same table must yield `[201, 409]`."""
    ctx = await _load_seeded_context(seeded_isolated_db)
    settings, apps = _build_apps(seeded_isolated_db, fake_redis)
    if not has_close_bill_route(apps["billing"]):
        pytest.skip("billing-reports-service POST /api/v1/bills/close not yet merged onto dev.")

    bistro_waiter_h = _auth_headers(
        user_id=ctx.bistro.waiter_id,
        tenant_id=ctx.bistro.tenant_id,
        role=UserRole.WAITER,
        settings=settings["order"],
    )
    bistro_chef_h = _auth_headers(
        user_id=ctx.bistro.chef_id,
        tenant_id=ctx.bistro.tenant_id,
        role=UserRole.CHEF,
        settings=settings["order"],
    )
    bistro_cashier_h = _auth_headers(
        user_id=ctx.bistro.cashier_id,
        tenant_id=ctx.bistro.tenant_id,
        role=UserRole.CASHIER,
        settings=settings["billing"],
    )

    table_8 = ctx.bistro.tables[7]
    item_1 = ctx.bistro.items[0]

    async with (
        AsyncClient(
            transport=ASGITransport(app=apps["order"]),
            base_url="http://order-test",
        ) as order_client,
        AsyncClient(
            transport=ASGITransport(app=apps["billing"]),
            base_url="http://billing-test",
        ) as billing_client,
    ):
        order_8 = await _place_waiter_order(
            order_client,
            headers=bistro_waiter_h,
            table_id=table_8.id,
            items=[(item_1.id, 2)],
        )
        await _mark_order_ready(
            order_client,
            chef_headers=bistro_chef_h,
            order_id=order_8["order_id"],
        )

        res_a, res_b = await asyncio.gather(
            billing_client.post(
                "/api/v1/bills/close",
                headers=bistro_cashier_h,
                json={"table_id": str(table_8.id), "payment_method": "card"},
            ),
            billing_client.post(
                "/api/v1/bills/close",
                headers=bistro_cashier_h,
                json={"table_id": str(table_8.id), "payment_method": "cash"},
            ),
        )
        assert sorted([res_a.status_code, res_b.status_code]) == [201, 409]

    async with seeded_isolated_db.tenant_session(ctx.bistro.tenant_id) as verify_session:
        bills = (
            await verify_session.execute(select(Bill).where(Bill.table_id == table_8.id))
        ).scalars().all()
        assert len(bills) == 1


@pytest.mark.asyncio
async def test_revenue_report_consistency_rbac_and_tenant_isolation_api(
    seeded_isolated_db: IsolatedTestDB,
    fake_redis: InMemoryRedis,
) -> None:
    """Verify `GET /api/v1/reports/revenue` cent accuracy, RBAC, date checks, and RLS isolation."""
    ctx = await _load_seeded_context(seeded_isolated_db)
    settings, apps = _build_apps(seeded_isolated_db, fake_redis)
    if not (
        has_close_bill_route(apps["billing"]) and has_revenue_report_route(apps["billing"])
    ):
        pytest.skip("billing-reports-service close/revenue routes not yet merged onto dev.")

    bistro_waiter_h = _auth_headers(
        user_id=ctx.bistro.waiter_id,
        tenant_id=ctx.bistro.tenant_id,
        role=UserRole.WAITER,
        settings=settings["billing"],
    )
    bistro_chef_h = _auth_headers(
        user_id=ctx.bistro.chef_id,
        tenant_id=ctx.bistro.tenant_id,
        role=UserRole.CHEF,
        settings=settings["billing"],
    )
    bistro_cashier_h = _auth_headers(
        user_id=ctx.bistro.cashier_id,
        tenant_id=ctx.bistro.tenant_id,
        role=UserRole.CASHIER,
        settings=settings["billing"],
    )
    bistro_mgr_h = _auth_headers(
        user_id=ctx.bistro.manager_id,
        tenant_id=ctx.bistro.tenant_id,
        role=UserRole.MANAGER,
        settings=settings["billing"],
    )
    aegean_waiter_h = _auth_headers(
        user_id=ctx.aegean.waiter_id,
        tenant_id=ctx.aegean.tenant_id,
        role=UserRole.WAITER,
        settings=settings["order"],
    )
    aegean_chef_h = _auth_headers(
        user_id=ctx.aegean.chef_id,
        tenant_id=ctx.aegean.tenant_id,
        role=UserRole.CHEF,
        settings=settings["order"],
    )
    aegean_cashier_h = _auth_headers(
        user_id=ctx.aegean.cashier_id,
        tenant_id=ctx.aegean.tenant_id,
        role=UserRole.CASHIER,
        settings=settings["billing"],
    )
    aegean_mgr_h = _auth_headers(
        user_id=ctx.aegean.manager_id,
        tenant_id=ctx.aegean.tenant_id,
        role=UserRole.MANAGER,
        settings=settings["billing"],
    )

    t1, t2, t3, t4 = ctx.bistro.tables[:4]
    item_1, item_2, item_3 = ctx.bistro.items[:3]
    aegean_t1 = ctx.aegean.tables[0]
    aegean_item = ctx.aegean.items[0]

    async with (
        AsyncClient(
            transport=ASGITransport(app=apps["order"]),
            base_url="http://order-test",
        ) as order_client,
        AsyncClient(
            transport=ASGITransport(app=apps["billing"]),
            base_url="http://billing-test",
        ) as billing_client,
    ):
        # Bistro closed bill 1 (Table 1, 2 orders, card)
        o1a = await _place_waiter_order(
            order_client,
            headers=bistro_waiter_h,
            table_id=t1.id,
            items=[(item_1.id, 2), (item_2.id, 1)],
        )
        o1b = await _place_waiter_order(
            order_client,
            headers=bistro_waiter_h,
            table_id=t1.id,
            items=[(item_1.id, 1)],
        )
        for oid in (o1a["order_id"], o1b["order_id"]):
            await _mark_order_ready(order_client, chef_headers=bistro_chef_h, order_id=oid)
        b1_res = await billing_client.post(
            "/api/v1/bills/close",
            headers=bistro_cashier_h,
            json={"table_id": str(t1.id), "payment_method": "card"},
        )
        assert b1_res.status_code == 201, b1_res.text

        # Bistro closed bill 2 (Table 2, cash)
        o2 = await _place_waiter_order(
            order_client,
            headers=bistro_waiter_h,
            table_id=t2.id,
            items=[(item_2.id, 3), (item_3.id, 2)],
        )
        await _mark_order_ready(order_client, chef_headers=bistro_chef_h, order_id=o2["order_id"])
        b2_res = await billing_client.post(
            "/api/v1/bills/close",
            headers=bistro_cashier_h,
            json={"table_id": str(t2.id), "payment_method": "cash"},
        )
        assert b2_res.status_code == 201, b2_res.text

        # Bistro closed bill 3 (Table 3, card, plus 1 cancelled order that must be excluded)
        o3_ok = await _place_waiter_order(
            order_client,
            headers=bistro_waiter_h,
            table_id=t3.id,
            items=[(item_3.id, 1)],
        )
        o3_cancel = await _place_waiter_order(
            order_client,
            headers=bistro_waiter_h,
            table_id=t3.id,
            items=[(item_1.id, 4)],
        )
        assert (
            await order_client.patch(
                f"/api/v1/orders/{o3_cancel['order_id']}/cancel",
                headers=bistro_waiter_h,
                json={"reason": "Exclude cancelled order"},
            )
        ).status_code == 200
        await _mark_order_ready(
            order_client,
            chef_headers=bistro_chef_h,
            order_id=o3_ok["order_id"],
        )
        b3_res = await billing_client.post(
            "/api/v1/bills/close",
            headers=bistro_cashier_h,
            json={"table_id": str(t3.id), "payment_method": "card"},
        )
        assert b3_res.status_code == 201, b3_res.text

        # Bistro unpaid ready order on Table 4 (must NOT appear in revenue report)
        o4_unpaid = await _place_waiter_order(
            order_client,
            headers=bistro_waiter_h,
            table_id=t4.id,
            items=[(item_1.id, 5)],
        )
        await _mark_order_ready(
            order_client,
            chef_headers=bistro_chef_h,
            order_id=o4_unpaid["order_id"],
        )

        # Aegean closed bill (must NOT leak into Bistro revenue report)
        oa = await _place_waiter_order(
            order_client,
            headers=aegean_waiter_h,
            table_id=aegean_t1.id,
            items=[(aegean_item.id, 2)],
        )
        await _mark_order_ready(order_client, chef_headers=aegean_chef_h, order_id=oa["order_id"])
        ba_res = await billing_client.post(
            "/api/v1/bills/close",
            headers=aegean_cashier_h,
            json={"table_id": str(aegean_t1.id), "payment_method": "cash"},
        )
        assert ba_res.status_code == 201, ba_res.text

        bistro_bills = [b1_res.json(), b2_res.json(), b3_res.json()]
        aegean_bills = [ba_res.json()]

        bill_days = [_parse_utc_date(b["closed_at"]) for b in bistro_bills + aegean_bills]
        min_day = min(bill_days) - timedelta(days=2)
        max_day = max(bill_days)

        # RBAC: non-manager roles rejected with 403 Forbidden
        for denied_h in (bistro_waiter_h, bistro_chef_h, bistro_cashier_h):
            denied = await billing_client.get(
                f"/api/v1/reports/revenue?from={min_day.isoformat()}&to={max_day.isoformat()}",
                headers=denied_h,
            )
            assert denied.status_code == 403, denied.text

        # Invalid date ranges rejected
        reversed_res = await billing_client.get(
            f"/api/v1/reports/revenue?from={max_day.isoformat()}&to={min_day.isoformat()}",
            headers=bistro_mgr_h,
        )
        assert reversed_res.status_code == 400, reversed_res.text

        bad_fmt_res = await billing_client.get(
            "/api/v1/reports/revenue?from=not-a-date&to=2026-12-14",
            headers=bistro_mgr_h,
        )
        assert bad_fmt_res.status_code in (400, 422), bad_fmt_res.text

        bistro_report_res = await billing_client.get(
            f"/api/v1/reports/revenue?from={min_day.isoformat()}&to={max_day.isoformat()}",
            headers=bistro_mgr_h,
        )
        assert bistro_report_res.status_code == 200, bistro_report_res.text
        assert_revenue_report_matches_closed_bills(
            bistro_report_res.json(),
            bistro_bills,
            expected_from=min_day,
            expected_to=max_day,
            expected_currency=ctx.bistro.currency,
        )

        aegean_report_res = await billing_client.get(
            f"/api/v1/reports/revenue?from={min_day.isoformat()}&to={max_day.isoformat()}",
            headers=aegean_mgr_h,
        )
        assert aegean_report_res.status_code == 200, aegean_report_res.text
        assert_revenue_report_matches_closed_bills(
            aegean_report_res.json(),
            aegean_bills,
            expected_from=min_day,
            expected_to=max_day,
            expected_currency=ctx.aegean.currency,
        )


@pytest.mark.asyncio
async def test_live_nginx_tls_scenario2_rbac_and_revenue_smoke(
    live_tls_base_url: str,
) -> None:
    """Non-destructive live Nginx TLS smoke check for Scenario 2 & FR-9 RBAC."""
    password = os.getenv("SEED_DEFAULT_PASSWORD", "DemoPass123!")
    async with httpx.AsyncClient(verify=False, timeout=15.0) as client:
        try:
            health = await client.get(f"{live_tls_base_url}/api/v1/bills/healthz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live Nginx gateway not reachable at {live_tls_base_url}: {exc}")
        assert health.status_code == 200

        tokens: dict[str, str] = {}
        for role, email in (
            ("waiter", "waiter@bistro.local"),
            ("cashier", "cashier@bistro.local"),
            ("manager", "manager@bistro.local"),
        ):
            login = await client.post(
                f"{live_tls_base_url}/api/v1/auth/login",
                json={"tenant_slug": "bistro-istanbul", "email": email, "password": password},
            )
            assert login.status_code == 200, login.text
            tokens[role] = login.json()["access_token"]

        tables_res = await client.get(
            f"{live_tls_base_url}/api/v1/tables",
            headers={"Authorization": f"Bearer {tokens['manager']}"},
        )
        assert tables_res.status_code == 200, tables_res.text
        sample_table_id = tables_res.json()["items"][0]["id"]

        close_probe = await client.post(
            f"{live_tls_base_url}/api/v1/bills/close",
            headers={"Authorization": f"Bearer {tokens['waiter']}"},
            json={"table_id": sample_table_id, "payment_method": "card"},
        )
        if close_probe.status_code not in (404, 405):
            assert close_probe.status_code == 403, close_probe.text

        today_str = datetime.now(UTC).date().isoformat()
        rev_cashier_probe = await client.get(
            f"{live_tls_base_url}/api/v1/reports/revenue?from={today_str}&to={today_str}",
            headers={"Authorization": f"Bearer {tokens['cashier']}"},
        )
        if rev_cashier_probe.status_code != 404:
            assert rev_cashier_probe.status_code == 403, rev_cashier_probe.text
            rev_mgr = await client.get(
                f"{live_tls_base_url}/api/v1/reports/revenue?from={today_str}&to={today_str}",
                headers={"Authorization": f"Bearer {tokens['manager']}"},
            )
            assert rev_mgr.status_code == 200, rev_mgr.text
            payload = rev_mgr.json()
            assert "summary" in payload
            assert "daily_series" in payload
            assert "top_items" in payload
