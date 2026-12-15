"""Live isolated PostgreSQL + RLS tests for Day 07 POST /api/v1/orders idempotency."""

from __future__ import annotations

import asyncio
import importlib
import sys
from pathlib import Path
from types import ModuleType
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis, IsolatedTestDB

from shared.models import IdempotencyKey, MenuItem, Order, RestaurantTable, Tenant, User, UserRole
from shared.security import create_access_token

ROOT_DIR = Path(__file__).resolve().parents[2]


def _load_order_modules() -> tuple[ModuleType, ModuleType]:
    service_path = ROOT_DIR / "services" / "order-service"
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
async def test_concurrent_order_idempotency_replay_conflict_and_rls_isolation(
    seeded_isolated_db: IsolatedTestDB,
    fake_redis: InMemoryRedis,
) -> None:
    config_mod, main_mod = _load_order_modules()
    settings = config_mod.OrderServiceSettings(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )

    async with seeded_isolated_db.admin_session_factory() as admin_session:
        tenants = (await admin_session.execute(select(Tenant))).scalars().all()
        by_slug = {tenant.slug: tenant for tenant in tenants}
        bistro = by_slug["bistro-istanbul"]
        aegean = by_slug["aegean-kitchen"]

    async with seeded_isolated_db.tenant_session(bistro.id) as session_a:
        bistro_waiter = next(
            u
            for u in (await session_a.execute(select(User))).scalars().all()
            if u.role == UserRole.WAITER.value
        )
        bistro_table = (
            await session_a.execute(
                select(RestaurantTable).order_by(RestaurantTable.table_number.asc())
            )
        ).scalars().first()
        bistro_item = (
            await session_a.execute(
                select(MenuItem).where(MenuItem.stock_qty > 0).order_by(MenuItem.name.asc())
            )
        ).scalars().first()
        assert bistro_table is not None and bistro_item is not None

    async with seeded_isolated_db.tenant_session(aegean.id) as session_b:
        aegean_waiter = next(
            u
            for u in (await session_b.execute(select(User))).scalars().all()
            if u.role == UserRole.WAITER.value
        )
        aegean_table = (
            await session_b.execute(
                select(RestaurantTable).order_by(RestaurantTable.table_number.asc())
            )
        ).scalars().first()
        aegean_item = (
            await session_b.execute(
                select(MenuItem).where(MenuItem.stock_qty > 0).order_by(MenuItem.name.asc())
            )
        ).scalars().first()
        assert aegean_table is not None and aegean_item is not None

    bistro_token = create_access_token(
        user_id=bistro_waiter.id, tenant_id=bistro.id, role=UserRole.WAITER, settings=settings
    )
    aegean_token = create_access_token(
        user_id=aegean_waiter.id, tenant_id=aegean.id, role=UserRole.WAITER, settings=settings
    )

    app = main_mod.create_app(
        settings,
        redis_client=fake_redis,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )

    shared_idem_key = str(uuid4())
    bistro_payload = {
        "table_id": str(bistro_table.id),
        "items": [{"menu_item_id": str(bistro_item.id), "quantity": 2, "notes": "Less salt"}],
    }

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Double-tap concurrency test: two simultaneous POSTs share the same Idempotency-Key.
        res_one, res_two = await asyncio.gather(
            client.post(
                "/api/v1/orders",
                headers={
                    "Authorization": f"Bearer {bistro_token}",
                    "Idempotency-Key": shared_idem_key,
                },
                json=bistro_payload,
            ),
            client.post(
                "/api/v1/orders",
                headers={
                    "Authorization": f"Bearer {bistro_token}",
                    "Idempotency-Key": shared_idem_key,
                },
                json=bistro_payload,
            ),
        )
        assert res_one.status_code == 201
        assert res_two.status_code == 201
        assert res_one.json() == res_two.json()
        bistro_order_id = UUID(res_one.json()["order_id"])

        # 2. Same Idempotency-Key with altered payload -> 409 Conflict.
        conflict = await client.post(
            "/api/v1/orders",
            headers={
                "Authorization": f"Bearer {bistro_token}",
                "Idempotency-Key": shared_idem_key,
            },
            json={
                "table_id": str(bistro_table.id),
                "items": [{"menu_item_id": str(bistro_item.id), "quantity": 1}],
            },
        )
        assert conflict.status_code == 409

        # 3. Tenant B using the identical Idempotency-Key UUID succeeds independently (RLS scoped).
        aegean_res = await client.post(
            "/api/v1/orders",
            headers={
                "Authorization": f"Bearer {aegean_token}",
                "Idempotency-Key": shared_idem_key,
            },
            json={
                "table_id": str(aegean_table.id),
                "items": [{"menu_item_id": str(aegean_item.id), "quantity": 1}],
            },
        )
        assert aegean_res.status_code == 201
        assert UUID(aegean_res.json()["order_id"]) != bistro_order_id

    async with seeded_isolated_db.tenant_session(bistro.id) as verify_a:
        bistro_orders = (await verify_a.execute(select(Order))).scalars().all()
        bistro_keys = (await verify_a.execute(select(IdempotencyKey))).scalars().all()
        assert len(bistro_orders) == 1
        assert bistro_orders[0].id == bistro_order_id
        assert len(bistro_keys) == 1
        assert bistro_keys[0].key == shared_idem_key
