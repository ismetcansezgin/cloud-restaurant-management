"""Live PostgreSQL RLS, concurrency, and Nginx TLS integration tests for Day 12."""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from uuid import UUID

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from tests.conftest import TEST_JWT_SECRET, InMemoryRedis, IsolatedTestDB

from shared.audit import AuditAction
from shared.models import (
    AuditLog,
    Bill,
    MenuItem,
    Order,
    OrderItem,
    OrderSource,
    OrderStatus,
    RestaurantTable,
    TableStatus,
    Tenant,
    User,
    UserRole,
)
from shared.redis_client import tables_channel
from shared.security import create_access_token

ROOT_DIR = Path(__file__).resolve().parents[2]


def _load_billing_modules() -> tuple[ModuleType, ModuleType]:
    service_path = ROOT_DIR / "services" / "billing-reports-service"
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
async def test_close_bill_concurrent_double_close_and_revenue_report_live_rls(
    seeded_isolated_db: IsolatedTestDB,
    fake_redis: InMemoryRedis,
) -> None:
    config_mod, main_mod = _load_billing_modules()
    settings = config_mod.BillingReportsServiceSettings(jwt_secret_key=TEST_JWT_SECRET)

    async with seeded_isolated_db.admin_session_factory() as admin_session:
        tenants = (await admin_session.execute(select(Tenant))).scalars().all()
        by_slug = {tenant.slug: tenant for tenant in tenants}
        bistro = by_slug["bistro-istanbul"]
        aegean = by_slug["aegean-kitchen"]

    now = datetime.now(UTC).replace(microsecond=0)

    async with seeded_isolated_db.tenant_session(bistro.id) as session_a:
        users_a = (await session_a.execute(select(User))).scalars().all()
        cashier_a = next(u for u in users_a if u.role == UserRole.CASHIER.value)
        manager_a = next(u for u in users_a if u.role == UserRole.MANAGER.value)
        waiter_a = next(u for u in users_a if u.role == UserRole.WAITER.value)

        tables_a = (
            await session_a.execute(
                select(RestaurantTable).order_by(RestaurantTable.table_number.asc())
            )
        ).scalars().all()
        table_1 = tables_a[0]
        table_2 = tables_a[1]
        table_1.status = TableStatus.OCCUPIED.value
        table_2.status = TableStatus.AWAITING_ORDER.value

        items_a = (
            await session_a.execute(
                select(MenuItem).where(MenuItem.stock_qty > 0).order_by(MenuItem.name.asc())
            )
        ).scalars().all()
        item_1, item_2 = items_a[0], items_a[1]

        # Table 1: ready order (will be raced by two simultaneous cashiers)
        o_t1 = Order(
            tenant_id=bistro.id,
            table_id=table_1.id,
            created_by_user_id=waiter_a.id,
            source=OrderSource.WAITER.value,
            status=OrderStatus.READY.value,
            subtotal=item_1.price * 2,
            created_at=now,
            updated_at=now,
        )
        # Table 2: preparing order (Alt Flow A -> 409)
        o_t2_prep = Order(
            tenant_id=bistro.id,
            table_id=table_2.id,
            source=OrderSource.QR.value,
            status=OrderStatus.PREPARING.value,
            subtotal=item_2.price,
            created_at=now,
            updated_at=now,
        )
        session_a.add_all([o_t1, o_t2_prep])
        await session_a.flush()
        session_a.add_all(
            [
                OrderItem(
                    tenant_id=bistro.id,
                    order_id=o_t1.id,
                    menu_item_id=item_1.id,
                    item_name=item_1.name,
                    quantity=2,
                    unit_price=item_1.price,
                    line_total=item_1.price * 2,
                    created_at=now,
                ),
                OrderItem(
                    tenant_id=bistro.id,
                    order_id=o_t2_prep.id,
                    menu_item_id=item_2.id,
                    item_name=item_2.name,
                    quantity=1,
                    unit_price=item_2.price,
                    line_total=item_2.price,
                    created_at=now,
                ),
            ]
        )

    async with seeded_isolated_db.tenant_session(aegean.id) as session_b:
        users_b = (await session_b.execute(select(User))).scalars().all()
        manager_b = next(u for u in users_b if u.role == UserRole.MANAGER.value)
        cashier_b = next(u for u in users_b if u.role == UserRole.CASHIER.value)

    app = main_mod.create_app(
        settings,
        redis_client=fake_redis,
        db_engine=seeded_isolated_db.app_engine,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )

    def _headers(user: User, tenant_id: UUID) -> dict[str, str]:
        tok = create_access_token(
            user_id=user.id,
            tenant_id=tenant_id,
            role=user.role,
            settings=settings,
        )
        return {"Authorization": f"Bearer {tok}"}

    bistro_cashier_h = _headers(cashier_a, bistro.id)
    bistro_mgr_h = _headers(manager_a, bistro.id)
    bistro_waiter_h = _headers(waiter_a, bistro.id)
    aegean_cashier_h = _headers(cashier_b, aegean.id)
    aegean_mgr_h = _headers(manager_b, aegean.id)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Alt Flow A: preparing order blocks Table 2 close
        blocked = await client.post(
            "/api/v1/bills/close",
            headers=bistro_cashier_h,
            json={"table_id": str(table_2.id), "payment_method": "cash"},
        )
        assert blocked.status_code == 409
        assert blocked.json()["blocking_order_ids"] == [str(o_t2_prep.id)]

        # Alt Flow B: waiter & manager denied on close
        assert (
            await client.post(
                "/api/v1/bills/close",
                headers=bistro_waiter_h,
                json={"table_id": str(table_1.id), "payment_method": "card"},
            )
        ).status_code == 403
        assert (
            await client.post(
                "/api/v1/bills/close",
                headers=aegean_cashier_h,
                json={"table_id": str(table_1.id), "payment_method": "card"},
            )
        ).status_code == 404

        # Concurrent double-close race on Table 1 -> strictly [201, 409]
        fake_redis.published.clear()
        r1, r2 = await asyncio.gather(
            client.post(
                "/api/v1/bills/close",
                headers=bistro_cashier_h,
                json={"table_id": str(table_1.id), "payment_method": "card"},
            ),
            client.post(
                "/api/v1/bills/close",
                headers=bistro_cashier_h,
                json={"table_id": str(table_1.id), "payment_method": "card"},
            ),
        )
        statuses = sorted([r1.status_code, r2.status_code])
        assert statuses == [201, 409], (
            f"Expected [201, 409], got {[r1.status_code, r2.status_code]}"
        )
        winner = r1.json() if r1.status_code == 201 else r2.json()

        # Verify single Bill, single BILL_CLOSED audit, and table_status_changed event
        async with seeded_isolated_db.tenant_session(bistro.id) as verify_session:
            bills = (await verify_session.execute(select(Bill))).scalars().all()
            assert len(bills) == 1
            assert str(bills[0].id) == winner["bill_id"]

            tbl = (
                await verify_session.execute(
                    select(RestaurantTable).where(RestaurantTable.id == table_1.id)
                )
            ).scalar_one()
            assert tbl.status == TableStatus.EMPTY.value

            audits = (
                await verify_session.execute(
                    select(AuditLog).where(AuditLog.action == AuditAction.BILL_CLOSED.value)
                )
            ).scalars().all()
            assert len(audits) == 1
            assert audits[0].entity_id == bills[0].id

        channel_events = [
            json.loads(payload)
            for ch, payload in fake_redis.published
            if ch == tables_channel(bistro.id)
        ]
        assert any(
            ev.get("event") == "table_status_changed"
            and ev.get("table_id") == str(table_1.id)
            and ev.get("status") == TableStatus.EMPTY.value
            for ev in channel_events
        )

        # Printable receipt parity & history
        detail_res = await client.get(
            f"/api/v1/bills/{winner['bill_id']}",
            headers=bistro_mgr_h,
        )
        assert detail_res.status_code == 200
        assert detail_res.json() == winner

        day_str = winner["closed_at"][:10]
        prev_day = (datetime.fromisoformat(day_str).date() - timedelta(days=1)).isoformat()

        hist_res = await client.get(
            f"/api/v1/bills/history?from={prev_day}&to={day_str}",
            headers=bistro_cashier_h,
        )
        assert hist_res.status_code == 200
        assert hist_res.json()["total"] == 1

        # Revenue report matches closed bill to the cent & isolates Aegean Kitchen
        rev_bistro = await client.get(
            f"/api/v1/reports/revenue?from={prev_day}&to={day_str}",
            headers=bistro_mgr_h,
        )
        assert rev_bistro.status_code == 200, rev_bistro.text
        rev_data = rev_bistro.json()
        assert rev_data["from"] == prev_day
        assert rev_data["to"] == day_str
        assert rev_data["summary"]["closed_bill_count"] == 1
        assert rev_data["summary"]["total_revenue"] == winner["grand_total"]
        assert rev_data["summary"]["total_subtotal"] == winner["subtotal"]
        assert rev_data["summary"]["total_tax"] == winner["tax_amount"]
        assert rev_data["summary"]["payment_breakdown"] == {
            "cash": "0.00",
            "card": winner["grand_total"],
        }
        assert len(rev_data["daily_series"]) == 2
        assert rev_data["daily_series"][0] == {"date": prev_day, "revenue": "0.00", "bill_count": 0}
        assert rev_data["daily_series"][1]["revenue"] == winner["grand_total"]
        assert rev_data["top_items"][0]["menu_item_id"] == str(item_1.id)
        assert rev_data["top_items"][0]["quantity_sold"] == 2

        rev_aegean = await client.get(
            f"/api/v1/reports/revenue?from={prev_day}&to={day_str}",
            headers=aegean_mgr_h,
        )
        assert rev_aegean.status_code == 200
        assert rev_aegean.json()["summary"]["closed_bill_count"] == 0
        assert rev_aegean.json()["summary"]["total_revenue"] == "0.00"


@pytest.mark.asyncio
async def test_live_nginx_tls_close_history_and_revenue_rbac(
    live_tls_base_url: str,
) -> None:
    password = os.getenv("SEED_DEFAULT_PASSWORD", "DemoPass123!")
    async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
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
            assert login.status_code == 200
            tokens[role] = login.json()["access_token"]

        today = datetime.now(UTC).date().isoformat()

        hist_ok = await client.get(
            f"{live_tls_base_url}/api/v1/bills/history?from={today}&to={today}",
            headers={"Authorization": f"Bearer {tokens['cashier']}"},
        )
        assert hist_ok.status_code == 200
        assert "items" in hist_ok.json()

        hist_denied = await client.get(
            f"{live_tls_base_url}/api/v1/bills/history",
            headers={"Authorization": f"Bearer {tokens['waiter']}"},
        )
        assert hist_denied.status_code == 403

        rev_denied = await client.get(
            f"{live_tls_base_url}/api/v1/reports/revenue?from={today}&to={today}",
            headers={"Authorization": f"Bearer {tokens['cashier']}"},
        )
        assert rev_denied.status_code == 403

        rev_ok = await client.get(
            f"{live_tls_base_url}/api/v1/reports/revenue?from={today}&to={today}",
            headers={"Authorization": f"Bearer {tokens['manager']}"},
        )
        assert rev_ok.status_code == 200
        body = rev_ok.json()
        assert body["from"] == today
        assert body["to"] == today
        assert "summary" in body and "daily_series" in body and "top_items" in body
