"""Live isolated PostgreSQL + RLS integration tests for Day 07 menu-stock-service."""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis, IsolatedTestDB

from shared.audit import AuditAction
from shared.models import AuditLog, MenuItem, RestaurantTable, StockLedger, Tenant, User, UserRole
from shared.security import create_access_token, decode_qr_token

ROOT_DIR = Path(__file__).resolve().parents[2]


def _load_menu_modules() -> tuple[ModuleType, ModuleType]:
    service_path = ROOT_DIR / "services" / "menu-stock-service"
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
async def test_menu_stock_tables_and_qr_against_isolated_postgres_rls(
    seeded_isolated_db: IsolatedTestDB,
    fake_redis: InMemoryRedis,
) -> None:
    config_mod, main_mod = _load_menu_modules()
    settings = config_mod.MenuStockServiceSettings(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )

    async with seeded_isolated_db.admin_session_factory() as admin_session:
        tenants = (await admin_session.execute(select(Tenant))).scalars().all()
        by_slug = {tenant.slug: tenant for tenant in tenants}
        bistro = by_slug["bistro-istanbul"]
        aegean = by_slug["aegean-kitchen"]

    async with seeded_isolated_db.tenant_session(bistro.id) as session_a:
        bistro_users = (await session_a.execute(select(User))).scalars().all()
        bistro_mgr = next(u for u in bistro_users if u.role == UserRole.MANAGER.value)
        bistro_waiter = next(u for u in bistro_users if u.role == UserRole.WAITER.value)
        bistro_item = (
            await session_a.execute(
                select(MenuItem).where(MenuItem.stock_qty > 0).order_by(MenuItem.name.asc())
            )
        ).scalars().first()
        bistro_table = (
            await session_a.execute(
                select(RestaurantTable).order_by(RestaurantTable.table_number.asc())
            )
        ).scalars().first()
        assert bistro_item is not None
        assert bistro_table is not None

    async with seeded_isolated_db.tenant_session(aegean.id) as session_b:
        aegean_users = (await session_b.execute(select(User))).scalars().all()
        aegean_mgr = next(u for u in aegean_users if u.role == UserRole.MANAGER.value)
        aegean_item = (
            await session_b.execute(select(MenuItem).order_by(MenuItem.name.asc()))
        ).scalars().first()
        aegean_table = (
            await session_b.execute(
                select(RestaurantTable).order_by(RestaurantTable.table_number.asc())
            )
        ).scalars().first()
        assert aegean_item is not None
        assert aegean_table is not None

    bistro_mgr_token = create_access_token(
        user_id=bistro_mgr.id,
        tenant_id=bistro.id,
        role=UserRole.MANAGER,
        settings=settings,
    )
    bistro_waiter_token = create_access_token(
        user_id=bistro_waiter.id,
        tenant_id=bistro.id,
        role=UserRole.WAITER,
        settings=settings,
    )
    aegean_mgr_token = create_access_token(
        user_id=aegean_mgr.id,
        tenant_id=aegean.id,
        role=UserRole.MANAGER,
        settings=settings,
    )
    bistro_mgr_headers = {"Authorization": f"Bearer {bistro_mgr_token}"}
    bistro_waiter_headers = {"Authorization": f"Bearer {bistro_waiter_token}"}
    aegean_mgr_headers = {"Authorization": f"Bearer {aegean_mgr_token}"}

    app = main_mod.create_app(
        settings,
        redis_client=fake_redis,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Two consecutive manual stock adjustments on the same item (job_id=NULL rows).
        res_zero = await client.patch(
            f"/api/v1/menu/{bistro_item.id}/stock",
            headers=bistro_mgr_headers,
            json={"stock_qty": 0, "reason": "Sold out in kitchen"},
        )
        assert res_zero.status_code == 200
        assert res_zero.json()["is_sold_out"] is True

        res_restock = await client.patch(
            f"/api/v1/menu/{bistro_item.id}/stock",
            headers=bistro_mgr_headers,
            json={"stock_qty": 18, "reason": "Fresh prep batch"},
        )
        assert res_restock.status_code == 200
        assert res_restock.json()["is_sold_out"] is False

        # Cross-tenant stock update blocked by RLS -> 404.
        assert (
            await client.patch(
                f"/api/v1/menu/{aegean_item.id}/stock",
                headers=bistro_mgr_headers,
                json={"stock_qty": 0},
            )
        ).status_code == 404

        # 2. Table create: duplicate in same tenant -> 409; table 99 allowed per tenant.
        assert (
            await client.post(
                "/api/v1/tables",
                headers=bistro_mgr_headers,
                json={
                    "table_number": bistro_table.table_number,
                    "name": "Duplicate Table",
                    "capacity": 4,
                },
            )
        ).status_code == 409

        create_bistro_99 = await client.post(
            "/api/v1/tables",
            headers=bistro_mgr_headers,
            json={"table_number": 99, "name": "Bistro Terrace 99", "capacity": 6},
        )
        assert create_bistro_99.status_code == 201

        create_aegean_99 = await client.post(
            "/api/v1/tables",
            headers=aegean_mgr_headers,
            json={"table_number": 99, "name": "Aegean Terrace 99", "capacity": 6},
        )
        assert create_aegean_99.status_code == 201

        # 3. Waiter status update + cross-tenant 404.
        patch_status = await client.patch(
            f"/api/v1/tables/{bistro_table.id}",
            headers=bistro_waiter_headers,
            json={"status": "occupied"},
        )
        assert patch_status.status_code == 200
        assert patch_status.json()["status"] == "occupied"

        assert (
            await client.patch(
                f"/api/v1/tables/{aegean_table.id}",
                headers=bistro_mgr_headers,
                json={"status": "occupied"},
            )
        ).status_code == 404

        # 4. QR token rotation atomically increments qr_version and persists audit log.
        rotate_res = await client.post(
            f"/api/v1/tables/{bistro_table.id}/qr-token/rotate",
            headers=bistro_mgr_headers,
        )
        assert rotate_res.status_code == 200
        rotated_body = rotate_res.json()
        expected_version = bistro_table.qr_version + 1
        assert rotated_body["qr_version"] == expected_version

        decoded = decode_qr_token(rotated_body["qr_token"], settings=settings)
        assert decoded.tenant_id == bistro.id
        assert decoded.table_id == bistro_table.id
        assert decoded.qr_version == expected_version

    # Verify DB persistence under RLS and Redis Pub/Sub events.
    async with seeded_isolated_db.tenant_session(bistro.id) as verify_session:
        ledger_rows = (
            await verify_session.execute(
                select(StockLedger)
                .where(StockLedger.menu_item_id == bistro_item.id)
                .order_by(StockLedger.created_at.asc())
            )
        ).scalars().all()
        assert len(ledger_rows) == 2
        assert [row.remaining_stock for row in ledger_rows] == [0, 18]

        audit_rows = (
            await verify_session.execute(
                select(AuditLog).order_by(AuditLog.created_at.asc())
            )
        ).scalars().all()
        actions = [row.action for row in audit_rows]
        assert actions.count(AuditAction.STOCK_UPDATED.value) == 2
        assert actions.count(AuditAction.QR_TOKEN_ROTATED.value) == 1

    published_events = [json.loads(payload)["event"] for _, payload in fake_redis.published]
    assert published_events.count("stock_updated") == 2
    assert published_events.count("table_status_changed") == 1
