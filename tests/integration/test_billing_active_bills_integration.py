"""Live PostgreSQL RLS & Nginx TLS integration tests for Day 11 GET /api/v1/bills/active."""

from __future__ import annotations

import importlib
import os
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import ModuleType

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from tests.conftest import TEST_JWT_SECRET, InMemoryRedis, IsolatedTestDB

from shared.models import (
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
async def test_active_bills_and_preview_against_isolated_postgres_rls(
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

    # Seed Bistro Istanbul: Table 2 (closable), Table 5 (blocked by preparing), Table 7 (cancelled)
    async with seeded_isolated_db.tenant_session(bistro.id) as session_a:
        users_a = (await session_a.execute(select(User))).scalars().all()
        cashier_a = next(u for u in users_a if u.role == UserRole.CASHIER.value)
        manager_a = next(u for u in users_a if u.role == UserRole.MANAGER.value)
        waiter_a = next(u for u in users_a if u.role == UserRole.WAITER.value)
        chef_a = next(u for u in users_a if u.role == UserRole.CHEF.value)

        tables_a = (
            await session_a.execute(
                select(RestaurantTable).order_by(RestaurantTable.table_number.asc())
            )
        ).scalars().all()
        table_2 = next(t for t in tables_a if t.table_number == 2)
        table_5 = next(t for t in tables_a if t.table_number == 5)
        table_7 = next(t for t in tables_a if t.table_number == 7)
        table_2.status = TableStatus.OCCUPIED.value
        table_5.status = TableStatus.AWAITING_ORDER.value

        items_a = (
            await session_a.execute(
                select(MenuItem).where(MenuItem.stock_qty > 0).order_by(MenuItem.name.asc())
            )
        ).scalars().all()
        item_one, item_two = items_a[0], items_a[1]

        order_t2 = Order(
            tenant_id=bistro.id,
            table_id=table_2.id,
            created_by_user_id=waiter_a.id,
            source=OrderSource.WAITER.value,
            status=OrderStatus.READY.value,
            subtotal=item_one.price * 2,
            created_at=now,
            updated_at=now,
        )
        order_t5_ready = Order(
            tenant_id=bistro.id,
            table_id=table_5.id,
            source=OrderSource.QR.value,
            status=OrderStatus.READY.value,
            subtotal=item_one.price,
            created_at=now,
            updated_at=now,
        )
        order_t5_preparing = Order(
            tenant_id=bistro.id,
            table_id=table_5.id,
            source=OrderSource.QR.value,
            status=OrderStatus.PREPARING.value,
            subtotal=item_two.price,
            created_at=now + timedelta(minutes=2),
            updated_at=now + timedelta(minutes=2),
        )
        order_t7_cancelled = Order(
            tenant_id=bistro.id,
            table_id=table_7.id,
            source=OrderSource.WAITER.value,
            status=OrderStatus.CANCELLED.value,
            subtotal=item_one.price,
            created_at=now,
            updated_at=now,
        )
        session_a.add_all([order_t2, order_t5_ready, order_t5_preparing, order_t7_cancelled])
        await session_a.flush()

        session_a.add_all(
            [
                OrderItem(
                    tenant_id=bistro.id,
                    order_id=order_t2.id,
                    menu_item_id=item_one.id,
                    item_name=item_one.name,
                    quantity=2,
                    unit_price=item_one.price,
                    line_total=item_one.price * 2,
                    created_at=now,
                ),
                OrderItem(
                    tenant_id=bistro.id,
                    order_id=order_t5_ready.id,
                    menu_item_id=item_one.id,
                    item_name=item_one.name,
                    quantity=1,
                    unit_price=item_one.price,
                    line_total=item_one.price,
                    created_at=now,
                ),
                OrderItem(
                    tenant_id=bistro.id,
                    order_id=order_t5_preparing.id,
                    menu_item_id=item_two.id,
                    item_name=item_two.name,
                    quantity=1,
                    unit_price=item_two.price,
                    line_total=item_two.price,
                    created_at=now + timedelta(minutes=2),
                ),
                OrderItem(
                    tenant_id=bistro.id,
                    order_id=order_t7_cancelled.id,
                    menu_item_id=item_one.id,
                    item_name=item_one.name,
                    quantity=1,
                    unit_price=item_one.price,
                    line_total=item_one.price,
                    created_at=now,
                ),
            ]
        )

    # Seed Aegean Kitchen: Table 1 open order (must stay isolated from Bistro Istanbul)
    async with seeded_isolated_db.tenant_session(aegean.id) as session_b:
        users_b = (await session_b.execute(select(User))).scalars().all()
        cashier_b = next(u for u in users_b if u.role == UserRole.CASHIER.value)
        table_b1 = (
            await session_b.execute(
                select(RestaurantTable).order_by(RestaurantTable.table_number.asc())
            )
        ).scalars().first()
        assert table_b1 is not None
        item_b = (
            await session_b.execute(
                select(MenuItem).where(MenuItem.stock_qty > 0).order_by(MenuItem.name.asc())
            )
        ).scalars().first()
        assert item_b is not None

        order_b1 = Order(
            tenant_id=aegean.id,
            table_id=table_b1.id,
            source=OrderSource.QR.value,
            status=OrderStatus.DELIVERED.value,
            subtotal=item_b.price,
            created_at=now,
            updated_at=now,
        )
        session_b.add(order_b1)
        await session_b.flush()
        session_b.add(
            OrderItem(
                tenant_id=aegean.id,
                order_id=order_b1.id,
                menu_item_id=item_b.id,
                item_name=item_b.name,
                quantity=1,
                unit_price=item_b.price,
                line_total=item_b.price,
                created_at=now,
            )
        )

    app = main_mod.create_app(
        settings,
        redis_client=fake_redis,
        db_engine=seeded_isolated_db.app_engine,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )

    def _headers(user: User, tenant_id) -> dict[str, str]:
        token = create_access_token(
            user_id=user.id,
            tenant_id=tenant_id,
            role=user.role,
            settings=settings,
        )
        return {"Authorization": f"Bearer {token}"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # RBAC: waiter and chef rejected on /bills/active
        assert (
            await client.get("/api/v1/bills/active", headers=_headers(waiter_a, bistro.id))
        ).status_code == 403
        assert (
            await client.get("/api/v1/bills/active", headers=_headers(chef_a, bistro.id))
        ).status_code == 403

        # Cashier & Manager see strictly Bistro's Table 2 and Table 5 (not cancelled Table 7)
        for allowed_user in (cashier_a, manager_a):
            res = await client.get(
                "/api/v1/bills/active",
                headers=_headers(allowed_user, bistro.id),
            )
            assert res.status_code == 200
            rows = res.json()["tables"]
            assert [r["table_number"] for r in rows] == [2, 5]
            assert rows[0]["can_close"] is True
            assert rows[0]["open_order_count"] == 1
            assert rows[0]["unready_order_count"] == 0
            assert rows[1]["can_close"] is False
            assert rows[1]["open_order_count"] == 2
            assert rows[1]["unready_order_count"] == 1

            # Verify exact subtotal/tax/grand_total parity against /bills/table/{table_id}
            for row in rows:
                preview_res = await client.get(
                    f"/api/v1/bills/table/{row['table_id']}",
                    headers=_headers(allowed_user, bistro.id),
                )
                assert preview_res.status_code == 200
                preview = preview_res.json()
                assert Decimal(preview["subtotal"]) == Decimal(row["subtotal"])
                assert Decimal(preview["tax_amount"]) == Decimal(row["tax_amount"])
                assert Decimal(preview["grand_total"]) == Decimal(row["grand_total"])
                assert preview["can_close"] == row["can_close"]

        # Aegean Kitchen cashier sees strictly Aegean Table 1 (RLS isolation)
        res_b = await client.get(
            "/api/v1/bills/active",
            headers=_headers(cashier_b, aegean.id),
        )
        assert res_b.status_code == 200
        rows_b = res_b.json()["tables"]
        assert len(rows_b) == 1
        assert rows_b[0]["table_id"] == str(table_b1.id)
        assert rows_b[0]["can_close"] is True


@pytest.mark.asyncio
async def test_live_nginx_tls_active_bills_endpoint_and_rbac(
    live_tls_base_url: str,
) -> None:
    password = os.getenv("SEED_DEFAULT_PASSWORD", "DemoPass123!")
    async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
        try:
            health = await client.get(f"{live_tls_base_url}/api/v1/bills/healthz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live Nginx gateway not reachable at {live_tls_base_url}: {exc}")
        assert health.status_code == 200

        cashier_login = await client.post(
            f"{live_tls_base_url}/api/v1/auth/login",
            json={
                "tenant_slug": "bistro-istanbul",
                "email": "cashier@bistro.local",
                "password": password,
            },
        )
        assert cashier_login.status_code == 200
        cashier_token = cashier_login.json()["access_token"]

        active_res = await client.get(
            f"{live_tls_base_url}/api/v1/bills/active",
            headers={"Authorization": f"Bearer {cashier_token}"},
        )
        assert active_res.status_code == 200
        assert isinstance(active_res.json().get("tables"), list)

        waiter_login = await client.post(
            f"{live_tls_base_url}/api/v1/auth/login",
            json={
                "tenant_slug": "bistro-istanbul",
                "email": "waiter@bistro.local",
                "password": password,
            },
        )
        assert waiter_login.status_code == 200
        waiter_token = waiter_login.json()["access_token"]

        denied_res = await client.get(
            f"{live_tls_base_url}/api/v1/bills/active",
            headers={"Authorization": f"Bearer {waiter_token}"},
        )
        assert denied_res.status_code == 403
