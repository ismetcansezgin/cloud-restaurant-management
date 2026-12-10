"""Live PostgreSQL 16 + RLS concurrency & rollback tests for Day 08 order creation."""

from __future__ import annotations

import asyncio
import json
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis, IsolatedTestDB
from tests.integration.test_order_day07_idempotency_db import _load_order_modules

from shared.audit import AuditAction
from shared.models import (
    AuditLog,
    IdempotencyKey,
    MenuItem,
    Order,
    RestaurantTable,
    TableStatus,
    Tenant,
    User,
    UserRole,
)
from shared.redis_client import (
    STOCK_DEDUCTION_QUEUE,
    kds_channel,
    menu_cache_key,
    tables_channel,
)
from shared.security import create_access_token


@pytest.mark.asyncio
async def test_last_unit_concurrency_race_live_postgres(
    seeded_isolated_db: IsolatedTestDB,
    fake_redis: InMemoryRedis,
) -> None:
    config_mod, main_mod = _load_order_modules()
    settings = config_mod.OrderServiceSettings(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )

    async with seeded_isolated_db.admin_session_factory() as admin_session:
        bistro = (
            await admin_session.execute(select(Tenant).where(Tenant.slug == "bistro-istanbul"))
        ).scalar_one()

    async with seeded_isolated_db.tenant_session(bistro.id) as setup_session:
        waiter = next(
            user
            for user in (await setup_session.execute(select(User))).scalars().all()
            if user.role == UserRole.WAITER.value
        )
        table = (
            await setup_session.execute(
                select(RestaurantTable).order_by(RestaurantTable.table_number.asc())
            )
        ).scalars().first()
        scarce_item = (
            await setup_session.execute(select(MenuItem).order_by(MenuItem.name.asc()))
        ).scalars().first()
        assert table is not None and scarce_item is not None
        table.status = TableStatus.EMPTY.value
        scarce_item.stock_qty = 1
        scarce_item.is_available = True
        table_id = table.id
        table_number = table.table_number
        item_id = scarce_item.id

    await fake_redis.set(menu_cache_key(bistro.id), "stale-cache", ex=300)
    token = create_access_token(
        user_id=waiter.id,
        tenant_id=bistro.id,
        role=UserRole.WAITER,
        settings=settings,
    )
    app = main_mod.create_app(
        settings,
        redis_client=fake_redis,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )

    payload = {
        "table_id": str(table_id),
        "items": [{"menu_item_id": str(item_id), "quantity": 1}],
    }
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        res_one, res_two = await asyncio.gather(
            client.post(
                "/api/v1/orders",
                headers={"Authorization": f"Bearer {token}", "Idempotency-Key": str(uuid4())},
                json=payload,
            ),
            client.post(
                "/api/v1/orders",
                headers={"Authorization": f"Bearer {token}", "Idempotency-Key": str(uuid4())},
                json=payload,
            ),
        )

    statuses = sorted([res_one.status_code, res_two.status_code])
    assert statuses == [201, 400]

    winner = res_one if res_one.status_code == 201 else res_two
    loser = res_two if res_one.status_code == 201 else res_one
    winning_order_id = UUID(winner.json()["order_id"])

    assert loser.json() == {
        "detail": "This item is currently sold out",
        "menu_item_id": str(item_id),
    }

    async with seeded_isolated_db.tenant_session(bistro.id) as verify_session:
        db_item = (
            await verify_session.execute(select(MenuItem).where(MenuItem.id == item_id))
        ).scalar_one()
        db_table = (
            await verify_session.execute(
                select(RestaurantTable).where(RestaurantTable.id == table_id)
            )
        ).scalar_one()
        orders = (await verify_session.execute(select(Order))).scalars().all()
        audits = (
            await verify_session.execute(
                select(AuditLog).where(AuditLog.action == AuditAction.ORDER_CREATED.value)
            )
        ).scalars().all()

        assert db_item.stock_qty == 0
        assert db_table.status == TableStatus.AWAITING_ORDER.value
        assert len(orders) == 1
        assert orders[0].id == winning_order_id
        assert len(audits) == 1
        assert audits[0].entity_id == winning_order_id

    assert await fake_redis.get(menu_cache_key(bistro.id)) is None
    assert len(fake_redis.published) == 2
    by_channel = {channel: json.loads(raw) for channel, raw in fake_redis.published}
    assert by_channel[kds_channel(bistro.id)]["event"] == "new_order"
    assert by_channel[kds_channel(bistro.id)]["order_id"] == str(winning_order_id)
    assert by_channel[tables_channel(bistro.id)]["event"] == "table_status_changed"
    assert by_channel[tables_channel(bistro.id)]["table_number"] == table_number
    assert by_channel[tables_channel(bistro.id)]["status"] == TableStatus.AWAITING_ORDER.value

    queue_jobs = fake_redis.queues[STOCK_DEDUCTION_QUEUE]
    assert len(queue_jobs) == 1
    job = json.loads(queue_jobs[0])
    assert job["order_id"] == str(winning_order_id)
    assert job["items"] == [
        {"menu_item_id": str(item_id), "quantity": 1, "remaining_stock": 0}
    ]


@pytest.mark.asyncio
async def test_multi_item_partial_stock_rollback_live_postgres(
    seeded_isolated_db: IsolatedTestDB,
    fake_redis: InMemoryRedis,
) -> None:
    config_mod, main_mod = _load_order_modules()
    settings = config_mod.OrderServiceSettings(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )

    async with seeded_isolated_db.admin_session_factory() as admin_session:
        aegean = (
            await admin_session.execute(select(Tenant).where(Tenant.slug == "aegean-kitchen"))
        ).scalar_one()

    async with seeded_isolated_db.tenant_session(aegean.id) as setup_session:
        waiter = next(
            user
            for user in (await setup_session.execute(select(User))).scalars().all()
            if user.role == UserRole.WAITER.value
        )
        table = (
            await setup_session.execute(
                select(RestaurantTable).order_by(RestaurantTable.table_number.asc())
            )
        ).scalars().first()
        items = (await setup_session.execute(select(MenuItem))).scalars().all()
        assert table is not None and len(items) >= 2
        sorted_items = sorted(items, key=lambda row: str(row.id))
        item_a, item_b = sorted_items[0], sorted_items[1]
        item_a.stock_qty = 5
        item_a.is_available = True
        item_b.stock_qty = 1
        item_b.is_available = True
        table.status = TableStatus.EMPTY.value
        table_id = table.id
        item_a_id = item_a.id
        item_b_id = item_b.id

    token = create_access_token(
        user_id=waiter.id,
        tenant_id=aegean.id,
        role=UserRole.WAITER,
        settings=settings,
    )
    app = main_mod.create_app(
        settings,
        redis_client=fake_redis,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/v1/orders",
            headers={"Authorization": f"Bearer {token}", "Idempotency-Key": str(uuid4())},
            json={
                "table_id": str(table_id),
                "items": [
                    {"menu_item_id": str(item_a_id), "quantity": 2},
                    {"menu_item_id": str(item_b_id), "quantity": 2},
                ],
            },
        )

    assert response.status_code == 400
    assert response.json() == {
        "detail": "This item is currently sold out",
        "menu_item_id": str(item_b_id),
    }

    async with seeded_isolated_db.tenant_session(aegean.id) as verify_session:
        db_item_a = (
            await verify_session.execute(select(MenuItem).where(MenuItem.id == item_a_id))
        ).scalar_one()
        db_item_b = (
            await verify_session.execute(select(MenuItem).where(MenuItem.id == item_b_id))
        ).scalar_one()
        db_table = (
            await verify_session.execute(
                select(RestaurantTable).where(RestaurantTable.id == table_id)
            )
        ).scalar_one()
        orders = (await verify_session.execute(select(Order))).scalars().all()
        keys = (await verify_session.execute(select(IdempotencyKey))).scalars().all()
        audits = (
            await verify_session.execute(
                select(AuditLog).where(AuditLog.action == AuditAction.ORDER_CREATED.value)
            )
        ).scalars().all()

        assert db_item_a.stock_qty == 5
        assert db_item_b.stock_qty == 1
        assert db_table.status == TableStatus.EMPTY.value
        assert orders == []
        assert keys == []
        assert audits == []

    assert fake_redis.published == []
    assert fake_redis.queues == {}
