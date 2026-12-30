"""Live PostgreSQL 16 + RLS integration tests for Day 10 stock-worker & KDS lifecycle."""

from __future__ import annotations

import json
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis, IsolatedTestDB
from tests.integration.test_order_day07_idempotency_db import _load_order_modules
from tests.unit.test_stock_worker_day10 import _load_worker_module

from shared.audit import AuditAction
from shared.models import (
    AuditLog,
    MenuItem,
    Order,
    RestaurantTable,
    StockLedger,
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


async def _setup_tenant_actors(
    seeded_isolated_db: IsolatedTestDB,
    slug: str,
) -> tuple[UUID, dict[str, UUID], RestaurantTable, MenuItem]:
    async with seeded_isolated_db.admin_session_factory() as admin_session:
        tenant = (
            await admin_session.execute(select(Tenant).where(Tenant.slug == slug))
        ).scalar_one()

    async with seeded_isolated_db.tenant_session(tenant.id) as session:
        users = (await session.execute(select(User))).scalars().all()
        user_by_role = {user.role: user.id for user in users}
        table = (
            await session.execute(
                select(RestaurantTable).order_by(RestaurantTable.table_number.asc())
            )
        ).scalars().first()
        menu_item = (
            await session.execute(
                select(MenuItem)
                .where(MenuItem.is_available.is_(True), MenuItem.stock_qty >= 5)
                .order_by(MenuItem.name.asc())
            )
        ).scalars().first()
        assert table is not None and menu_item is not None
        table.status = TableStatus.EMPTY.value

    return tenant.id, user_by_role, table, menu_item


@pytest.mark.asyncio
async def test_order_enqueue_to_stock_worker_idempotent_ledger_live_postgres(
    seeded_isolated_db: IsolatedTestDB,
    fake_redis: InMemoryRedis,
) -> None:
    config_mod, main_mod = _load_order_modules()
    worker_mod = _load_worker_module()
    settings = config_mod.OrderServiceSettings(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )

    tenant_id, users, table, item = await _setup_tenant_actors(
        seeded_isolated_db,
        "bistro-istanbul",
    )
    starting_stock = item.stock_qty
    waiter_tok = create_access_token(
        user_id=users[UserRole.WAITER.value],
        tenant_id=tenant_id,
        role=UserRole.WAITER,
        settings=settings,
    )

    app = main_mod.create_app(
        settings,
        redis_client=fake_redis,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        order_res = await client.post(
            "/api/v1/orders",
            headers={"Authorization": f"Bearer {waiter_tok}", "Idempotency-Key": str(uuid4())},
            json={
                "table_id": str(table.id),
                "items": [{"menu_item_id": str(item.id), "quantity": 2}],
            },
        )
    assert order_res.status_code == 201
    order_id = UUID(order_res.json()["order_id"])

    queued_jobs = list(fake_redis.queues[STOCK_DEDUCTION_QUEUE])
    assert len(queued_jobs) == 1
    job_raw = queued_jobs[0]
    job_id = UUID(json.loads(job_raw)["job_id"])

    await fake_redis.set(menu_cache_key(tenant_id), "stale-menu", ex=300)
    fake_redis.published.clear()

    worker = worker_mod.StockWorker(seeded_isolated_db.app_session_factory, fake_redis)
    assert await worker.pop_and_process_once() is True

    # Replaying the exact same job must insert 0 duplicate rows (ON CONFLICT DO NOTHING).
    replay_res = await worker.process_raw_payload(job_raw)
    assert replay_res is not None
    assert replay_res.inserted_rows == 0

    async with seeded_isolated_db.tenant_session(tenant_id) as verify_session:
        ledger_rows = (
            await verify_session.execute(
                select(StockLedger).where(StockLedger.job_id == job_id)
            )
        ).scalars().all()
        assert len(ledger_rows) == 1
        assert ledger_rows[0].order_id == order_id
        assert ledger_rows[0].menu_item_id == item.id
        assert ledger_rows[0].delta_qty == -2
        assert ledger_rows[0].remaining_stock == starting_stock - 2

    assert await fake_redis.get(menu_cache_key(tenant_id)) is None
    stock_events = [
        json.loads(raw)
        for ch, raw in fake_redis.published
        if ch == tables_channel(tenant_id)
    ]
    assert stock_events[0]["event"] == "stock_updated"
    assert stock_events[0]["menu_item_id"] == str(item.id)
    assert stock_events[0]["stock_qty"] == starting_stock - 2


@pytest.mark.asyncio
async def test_kds_fifo_lifecycle_ready_delivered_and_rls_isolation_live_postgres(
    seeded_isolated_db: IsolatedTestDB,
    fake_redis: InMemoryRedis,
) -> None:
    config_mod, main_mod = _load_order_modules()
    settings = config_mod.OrderServiceSettings(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )

    tenant_a, users_a, table_a, item_a = await _setup_tenant_actors(
        seeded_isolated_db,
        "bistro-istanbul",
    )
    tenant_b, users_b, _, _ = await _setup_tenant_actors(
        seeded_isolated_db,
        "aegean-kitchen",
    )

    tok_a_waiter = create_access_token(
        user_id=users_a[UserRole.WAITER.value],
        tenant_id=tenant_a,
        role=UserRole.WAITER,
        settings=settings,
    )
    tok_a_chef = create_access_token(
        user_id=users_a[UserRole.CHEF.value],
        tenant_id=tenant_a,
        role=UserRole.CHEF,
        settings=settings,
    )
    tok_b_chef = create_access_token(
        user_id=users_b[UserRole.CHEF.value],
        tenant_id=tenant_b,
        role=UserRole.CHEF,
        settings=settings,
    )

    app = main_mod.create_app(
        settings,
        redis_client=fake_redis,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r1 = await client.post(
            "/api/v1/orders",
            headers={"Authorization": f"Bearer {tok_a_waiter}", "Idempotency-Key": str(uuid4())},
            json={
                "table_id": str(table_a.id),
                "items": [{"menu_item_id": str(item_a.id), "quantity": 1}],
            },
        )
        r2 = await client.post(
            "/api/v1/orders",
            headers={"Authorization": f"Bearer {tok_a_waiter}", "Idempotency-Key": str(uuid4())},
            json={
                "table_id": str(table_a.id),
                "items": [{"menu_item_id": str(item_a.id), "quantity": 1}],
            },
        )
        assert r1.status_code == 201 and r2.status_code == 201
        order_1_id = r1.json()["order_id"]
        order_2_id = r2.json()["order_id"]

        # FIFO KDS queue & RLS cross-tenant isolation
        kds_a = await client.get(
            "/api/v1/orders/kds",
            headers={"Authorization": f"Bearer {tok_a_chef}"},
        )
        assert kds_a.status_code == 200
        assert [o["order_id"] for o in kds_a.json()["orders"]] == [order_1_id, order_2_id]

        kds_b = await client.get(
            "/api/v1/orders/kds",
            headers={"Authorization": f"Bearer {tok_b_chef}"},
        )
        assert kds_b.status_code == 200
        assert kds_b.json()["orders"] == []

        assert (
            await client.patch(
                f"/api/v1/orders/{order_1_id}/ready",
                headers={"Authorization": f"Bearer {tok_b_chef}"},
            )
        ).status_code == 404

        fake_redis.published.clear()
        prep_res = await client.patch(
            f"/api/v1/orders/{order_1_id}/preparing",
            headers={"Authorization": f"Bearer {tok_a_chef}"},
        )
        assert prep_res.status_code == 200
        assert prep_res.json()["status"] == "preparing"

        ready_1 = await client.patch(
            f"/api/v1/orders/{order_1_id}/ready",
            headers={"Authorization": f"Bearer {tok_a_chef}"},
        )
        assert ready_1.status_code == 200
        assert ready_1.json()["table_status"] == "awaiting_order"

        ready_2 = await client.patch(
            f"/api/v1/orders/{order_2_id}/ready",
            headers={"Authorization": f"Bearer {tok_a_chef}"},
        )
        assert ready_2.status_code == 200
        assert ready_2.json()["table_status"] == "occupied"

        deliv_1 = await client.patch(
            f"/api/v1/orders/{order_1_id}/delivered",
            headers={"Authorization": f"Bearer {tok_a_waiter}"},
        )
        assert deliv_1.status_code == 200
        assert deliv_1.json()["status"] == "delivered"

    async with seeded_isolated_db.tenant_session(tenant_a) as verify_session:
        db_table = (
            await verify_session.execute(
                select(RestaurantTable).where(RestaurantTable.id == table_a.id)
            )
        ).scalar_one()
        assert db_table.status == TableStatus.OCCUPIED.value

        audits = (
            await verify_session.execute(
                select(AuditLog)
                .where(
                    AuditLog.entity_id.in_((UUID(order_1_id), UUID(order_2_id))),
                    AuditLog.action.in_(
                        (AuditAction.ORDER_READY.value, AuditAction.ORDER_DELIVERED.value)
                    ),
                )
                .order_by(AuditLog.created_at.asc())
            )
        ).scalars().all()
        assert len(audits) == 3

    kds_events = [
        json.loads(raw) for ch, raw in fake_redis.published if ch == kds_channel(tenant_a)
    ]
    assert [ev["event"] for ev in kds_events] == ["order_preparing", "order_ready", "order_ready"]


@pytest.mark.asyncio
async def test_cancel_order_restores_stock_recalculates_table_and_audits_live_postgres(
    seeded_isolated_db: IsolatedTestDB,
    fake_redis: InMemoryRedis,
) -> None:
    config_mod, main_mod = _load_order_modules()
    settings = config_mod.OrderServiceSettings(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )

    tenant_id, users, table, item = await _setup_tenant_actors(
        seeded_isolated_db,
        "bistro-istanbul",
    )
    starting_stock = item.stock_qty
    waiter_tok = create_access_token(
        user_id=users[UserRole.WAITER.value],
        tenant_id=tenant_id,
        role=UserRole.WAITER,
        settings=settings,
    )

    app = main_mod.create_app(
        settings,
        redis_client=fake_redis,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        order_res = await client.post(
            "/api/v1/orders",
            headers={"Authorization": f"Bearer {waiter_tok}", "Idempotency-Key": str(uuid4())},
            json={
                "table_id": str(table.id),
                "items": [{"menu_item_id": str(item.id), "quantity": 2}],
            },
        )
        assert order_res.status_code == 201
        order_id = UUID(order_res.json()["order_id"])

        await fake_redis.set(menu_cache_key(tenant_id), "cached-before-cancel", ex=300)
        fake_redis.published.clear()

        cancel_res = await client.patch(
            f"/api/v1/orders/{order_id}/cancel",
            headers={"Authorization": f"Bearer {waiter_tok}"},
            json={"reason": "Customer changed mind"},
        )
        assert cancel_res.status_code == 200
        assert cancel_res.json()["status"] == "cancelled"
        assert cancel_res.json()["table_status"] == "empty"

    assert await fake_redis.get(menu_cache_key(tenant_id)) is None

    async with seeded_isolated_db.tenant_session(tenant_id) as verify_session:
        db_item = (
            await verify_session.execute(select(MenuItem).where(MenuItem.id == item.id))
        ).scalar_one()
        assert db_item.stock_qty == starting_stock

        db_order = (
            await verify_session.execute(select(Order).where(Order.id == order_id))
        ).scalar_one()
        assert db_order.status == "cancelled"
        assert db_order.cancel_reason == "Customer changed mind"

        db_table = (
            await verify_session.execute(
                select(RestaurantTable).where(RestaurantTable.id == table.id)
            )
        ).scalar_one()
        assert db_table.status == TableStatus.EMPTY.value

        cancel_audit = (
            await verify_session.execute(
                select(AuditLog).where(
                    AuditLog.entity_id == order_id,
                    AuditLog.action == AuditAction.ORDER_CANCELLED.value,
                )
            )
        ).scalar_one()
        assert cancel_audit.metadata_["reason"] == "Customer changed mind"

    events = [json.loads(raw) for _, raw in fake_redis.published]
    assert [ev["event"] for ev in events] == [
        "order_cancelled",
        "stock_updated",
        "table_status_changed",
    ]
    assert events[1]["stock_qty"] == starting_stock
    assert events[2]["status"] == "empty"
