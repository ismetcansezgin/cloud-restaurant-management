"""Live isolated PostgreSQL + RLS integration tests for Day 08 table bill preview."""

from __future__ import annotations

import importlib
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import ModuleType

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update
from tests.conftest import TEST_JWT_SECRET, InMemoryRedis, IsolatedTestDB

from shared.models import (
    Bill,
    MenuItem,
    Order,
    OrderItem,
    OrderSource,
    OrderStatus,
    PaymentMethod,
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
async def test_table_bill_preview_against_isolated_postgres_rls(
    seeded_isolated_db: IsolatedTestDB,
    fake_redis: InMemoryRedis,
) -> None:
    config_mod, main_mod = _load_billing_modules()
    settings = config_mod.BillingReportsServiceSettings(
        jwt_secret_key=TEST_JWT_SECRET,
    )

    async with seeded_isolated_db.admin_session_factory() as admin_session:
        tenants = (await admin_session.execute(select(Tenant))).scalars().all()
        by_slug = {tenant.slug: tenant for tenant in tenants}
        bistro = by_slug["bistro-istanbul"]
        aegean = by_slug["aegean-kitchen"]

    async with seeded_isolated_db.tenant_session(bistro.id) as session_a:
        bistro_users = (await session_a.execute(select(User))).scalars().all()
        bistro_cashier = next(u for u in bistro_users if u.role == UserRole.CASHIER.value)
        bistro_waiter = next(u for u in bistro_users if u.role == UserRole.WAITER.value)
        bistro_chef = next(u for u in bistro_users if u.role == UserRole.CHEF.value)

        bistro_tables = (
            await session_a.execute(
                select(RestaurantTable).order_by(RestaurantTable.table_number.asc())
            )
        ).scalars().all()
        bistro_table = next((t for t in bistro_tables if t.table_number == 5), bistro_tables[0])
        bistro_table.status = TableStatus.AWAITING_ORDER.value

        bistro_items = (
            await session_a.execute(
                select(MenuItem).where(MenuItem.stock_qty > 0).order_by(MenuItem.name.asc())
            )
        ).scalars().all()
        assert len(bistro_items) >= 2
        item_one, item_two = bistro_items[0], bistro_items[1]

        now = datetime.now(UTC).replace(microsecond=0)
        closed_bill = Bill(
            tenant_id=bistro.id,
            table_id=bistro_table.id,
            cashier_user_id=bistro_cashier.id,
            payment_method=PaymentMethod.CARD.value,
            subtotal=item_one.price,
            tax_rate=bistro.tax_rate,
            tax_amount=(item_one.price * bistro.tax_rate).quantize(Decimal("0.01")),
            grand_total=(item_one.price * (Decimal("1") + bistro.tax_rate)).quantize(
                Decimal("0.01")
            ),
            currency=bistro.currency,
            closed_at=now - timedelta(hours=1),
        )
        session_a.add(closed_bill)
        await session_a.flush()

        order_ready = Order(
            tenant_id=bistro.id,
            table_id=bistro_table.id,
            created_by_user_id=bistro_waiter.id,
            source=OrderSource.WAITER.value,
            status=OrderStatus.READY.value,
            subtotal=item_one.price,
            created_at=now,
            updated_at=now,
        )
        order_preparing = Order(
            tenant_id=bistro.id,
            table_id=bistro_table.id,
            source=OrderSource.QR.value,
            status=OrderStatus.PREPARING.value,
            subtotal=(item_one.price + item_two.price).quantize(Decimal("0.01")),
            created_at=now + timedelta(minutes=3),
            updated_at=now + timedelta(minutes=3),
        )
        order_cancelled = Order(
            tenant_id=bistro.id,
            table_id=bistro_table.id,
            created_by_user_id=bistro_waiter.id,
            source=OrderSource.WAITER.value,
            status=OrderStatus.CANCELLED.value,
            subtotal=item_two.price,
            created_at=now + timedelta(minutes=1),
            updated_at=now + timedelta(minutes=1),
        )
        order_paid = Order(
            tenant_id=bistro.id,
            table_id=bistro_table.id,
            created_by_user_id=bistro_waiter.id,
            bill_id=closed_bill.id,
            source=OrderSource.WAITER.value,
            status=OrderStatus.PAID.value,
            subtotal=item_one.price,
            created_at=now - timedelta(hours=1),
            updated_at=now - timedelta(hours=1),
        )
        session_a.add_all([order_ready, order_preparing, order_cancelled, order_paid])
        await session_a.flush()

        session_a.add_all(
            [
                OrderItem(
                    tenant_id=bistro.id,
                    order_id=order_ready.id,
                    menu_item_id=item_one.id,
                    item_name=item_one.name,
                    quantity=1,
                    unit_price=item_one.price,
                    line_total=item_one.price,
                ),
                OrderItem(
                    tenant_id=bistro.id,
                    order_id=order_preparing.id,
                    menu_item_id=item_one.id,
                    item_name=item_one.name,
                    quantity=1,
                    unit_price=item_one.price,
                    line_total=item_one.price,
                ),
                OrderItem(
                    tenant_id=bistro.id,
                    order_id=order_preparing.id,
                    menu_item_id=item_two.id,
                    item_name=item_two.name,
                    quantity=1,
                    unit_price=item_two.price,
                    line_total=item_two.price,
                ),
                OrderItem(
                    tenant_id=bistro.id,
                    order_id=order_cancelled.id,
                    menu_item_id=item_two.id,
                    item_name=item_two.name,
                    quantity=2,
                    unit_price=item_two.price,
                    line_total=(item_two.price * 2).quantize(Decimal("0.01")),
                ),
                OrderItem(
                    tenant_id=bistro.id,
                    order_id=order_paid.id,
                    menu_item_id=item_one.id,
                    item_name=item_one.name,
                    quantity=1,
                    unit_price=item_one.price,
                    line_total=item_one.price,
                ),
            ]
        )

    async with seeded_isolated_db.tenant_session(aegean.id) as session_b:
        aegean_users = (await session_b.execute(select(User))).scalars().all()
        aegean_cashier = next(u for u in aegean_users if u.role == UserRole.CASHIER.value)

    bistro_cashier_headers = {
        "Authorization": (
            f"Bearer {create_access_token(user_id=bistro_cashier.id, tenant_id=bistro.id, role=UserRole.CASHIER, settings=settings)}"  # noqa: E501
        )
    }
    bistro_waiter_headers = {
        "Authorization": (
            f"Bearer {create_access_token(user_id=bistro_waiter.id, tenant_id=bistro.id, role=UserRole.WAITER, settings=settings)}"  # noqa: E501
        )
    }
    bistro_chef_headers = {
        "Authorization": (
            f"Bearer {create_access_token(user_id=bistro_chef.id, tenant_id=bistro.id, role=UserRole.CHEF, settings=settings)}"  # noqa: E501
        )
    }
    aegean_cashier_headers = {
        "Authorization": (
            f"Bearer {create_access_token(user_id=aegean_cashier.id, tenant_id=aegean.id, role=UserRole.CASHIER, settings=settings)}"  # noqa: E501
        )
    }

    expected_subtotal = (item_one.price * 2 + item_two.price).quantize(Decimal("0.01"))
    expected_tax = (expected_subtotal * bistro.tax_rate).quantize(Decimal("0.01"))
    expected_grand = (expected_subtotal + expected_tax).quantize(Decimal("0.01"))

    app = main_mod.create_app(
        settings,
        redis_client=fake_redis,
        db_engine=seeded_isolated_db.app_engine,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        # 1. Bistro cashier sees aggregated unpaid preview with blocking preparing order.
        res_preview = await client.get(
            f"/api/v1/bills/table/{bistro_table.id}",
            headers=bistro_cashier_headers,
        )
        assert res_preview.status_code == 200
        preview_body = res_preview.json()
        assert preview_body["can_close"] is False
        assert len(preview_body["blocking_orders"]) == 1
        assert preview_body["blocking_orders"][0]["order_id"] == str(order_preparing.id)
        assert preview_body["blocking_orders"][0]["status"] == "preparing"
        assert [o["order_id"] for o in preview_body["orders"]] == [
            str(order_ready.id),
            str(order_preparing.id),
        ]
        assert preview_body["subtotal"] == f"{expected_subtotal:.2f}"
        assert preview_body["tax_amount"] == f"{expected_tax:.2f}"
        assert preview_body["grand_total"] == f"{expected_grand:.2f}"
        assert preview_body["currency"] == bistro.currency

        # 2. Mark the preparing order delivered -> can_close flips to True for waiter.
        async with seeded_isolated_db.tenant_session(bistro.id) as session_a:
            await session_a.execute(
                update(Order)
                .where(Order.id == order_preparing.id)
                .values(status=OrderStatus.DELIVERED.value)
            )

        res_closable = await client.get(
            f"/api/v1/bills/table/{bistro_table.id}",
            headers=bistro_waiter_headers,
        )
        assert res_closable.status_code == 200
        closable_body = res_closable.json()
        assert closable_body["can_close"] is True
        assert closable_body["blocking_orders"] == []

        # 3. Chef role is forbidden from viewing bill previews.
        res_chef = await client.get(
            f"/api/v1/bills/table/{bistro_table.id}",
            headers=bistro_chef_headers,
        )
        assert res_chef.status_code == 403

        # 4. Cross-tenant RLS isolation hides Bistro table from Aegean cashier (404).
        res_cross_tenant = await client.get(
            f"/api/v1/bills/table/{bistro_table.id}",
            headers=aegean_cashier_headers,
        )
        assert res_cross_tenant.status_code == 404
