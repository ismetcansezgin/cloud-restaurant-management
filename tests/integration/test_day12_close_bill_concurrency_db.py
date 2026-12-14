"""Live PostgreSQL 16 + RLS cross-service concurrency tests (Day 12)."""

from __future__ import annotations

import asyncio
import json
from typing import Any
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis, IsolatedTestDB
from tests.integration.test_concurrent_stock_and_rls import load_service_modules

from shared.audit import AuditAction
from shared.models import (
    AuditLog,
    Bill,
    MenuItem,
    Order,
    OrderStatus,
    RestaurantTable,
    TableStatus,
    Tenant,
    User,
    UserRole,
)
from shared.redis_client import tables_channel
from shared.security import create_access_token, create_qr_token


async def _load_bistro_actors(
    seeded_isolated_db: IsolatedTestDB,
) -> tuple[UUID, dict[str, UUID], RestaurantTable, MenuItem]:
    async with seeded_isolated_db.admin_session_factory() as admin_session:
        tenant = (
            await admin_session.execute(select(Tenant).where(Tenant.slug == "bistro-istanbul"))
        ).scalar_one()

    async with seeded_isolated_db.tenant_session(tenant.id) as session:
        users = (await session.execute(select(User))).scalars().all()
        user_by_role = {u.role: u.id for u in users}
        table = (
            await session.execute(
                select(RestaurantTable).order_by(RestaurantTable.table_number.asc())
            )
        ).scalars().first()
        menu_item = (
            await session.execute(
                select(MenuItem)
                .where(MenuItem.is_available.is_(True), MenuItem.stock_qty >= 10)
                .order_by(MenuItem.name.asc())
            )
        ).scalars().first()
        assert table is not None and menu_item is not None
        table.status = TableStatus.EMPTY.value

    return tenant.id, user_by_role, table, menu_item


def _build_live_apps(
    seeded_isolated_db: IsolatedTestDB,
    fake_redis: InMemoryRedis,
) -> tuple[Any, Any, Any]:
    order_cfg_cls, create_order_app = load_service_modules(
        "order-service",
        "OrderServiceSettings",
    )
    order_cfg = order_cfg_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    order_app = create_order_app(
        order_cfg,
        redis_client=fake_redis,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )

    bill_cfg_cls, create_bill_app = load_service_modules(
        "billing-reports-service",
        "BillingReportsServiceSettings",
    )
    bill_cfg = bill_cfg_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    billing_app = create_bill_app(
        bill_cfg,
        redis_client=fake_redis,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )
    return order_cfg, order_app, billing_app


@pytest.mark.asyncio
async def test_five_concurrent_cashiers_close_bill_single_winner_live_postgres(
    seeded_isolated_db: IsolatedTestDB,
    fake_redis: InMemoryRedis,
) -> None:
    tenant_id, users, table, item = await _load_bistro_actors(seeded_isolated_db)
    settings, order_app, billing_app = _build_live_apps(seeded_isolated_db, fake_redis)

    waiter_tok = create_access_token(
        user_id=users[UserRole.WAITER.value],
        tenant_id=tenant_id,
        role=UserRole.WAITER,
        settings=settings,
    )
    chef_tok = create_access_token(
        user_id=users[UserRole.CHEF.value],
        tenant_id=tenant_id,
        role=UserRole.CHEF,
        settings=settings,
    )
    cashier_tok = create_access_token(
        user_id=users[UserRole.CASHIER.value],
        tenant_id=tenant_id,
        role=UserRole.CASHIER,
        settings=settings,
    )
    mgr_tok = create_access_token(
        user_id=users[UserRole.MANAGER.value],
        tenant_id=tenant_id,
        role=UserRole.MANAGER,
        settings=settings,
    )

    async with AsyncClient(transport=ASGITransport(app=order_app), base_url="http://order") as oc:
        o1 = await oc.post(
            "/api/v1/orders",
            headers={"Authorization": f"Bearer {waiter_tok}", "Idempotency-Key": str(uuid4())},
            json={
                "table_id": str(table.id),
                "items": [{"menu_item_id": str(item.id), "quantity": 2}],
            },
        )
        assert o1.status_code == 201
        assert (
            await oc.patch(
                f"/api/v1/orders/{o1.json()['order_id']}/ready",
                headers={"Authorization": f"Bearer {chef_tok}"},
            )
        ).status_code == 200

    fake_redis.published.clear()

    async with AsyncClient(
        transport=ASGITransport(app=billing_app), base_url="http://billing"
    ) as bc:
        responses = await asyncio.gather(
            *(
                bc.post(
                    "/api/v1/bills/close",
                    headers={"Authorization": f"Bearer {cashier_tok}"},
                    json={"table_id": str(table.id), "payment_method": "card"},
                )
                for _ in range(5)
            )
        )
        winners = [r for r in responses if r.status_code == 201]
        losers = [r for r in responses if r.status_code == 409]
        assert len(winners) == 1
        assert len(losers) == 4
        winner_bill = winners[0].json()

        today_str = winner_bill["closed_at"][:10]
        rev_res = await bc.get(
            f"/api/v1/reports/revenue?from={today_str}&to={today_str}",
            headers={"Authorization": f"Bearer {mgr_tok}"},
        )
        assert rev_res.status_code == 200
        summary = rev_res.json()["summary"]
        assert summary["closed_bill_count"] == 1
        assert summary["total_revenue"] == winner_bill["grand_total"]

    async with seeded_isolated_db.tenant_session(tenant_id) as verify_session:
        bills = (await verify_session.execute(select(Bill))).scalars().all()
        assert len(bills) == 1
        assert str(bills[0].id) == winner_bill["bill_id"]

        db_order = (
            await verify_session.execute(
                select(Order).where(Order.id == UUID(o1.json()["order_id"]))
            )
        ).scalar_one()
        assert db_order.status == OrderStatus.PAID.value
        assert db_order.bill_id == bills[0].id

        db_table = (
            await verify_session.execute(
                select(RestaurantTable).where(RestaurantTable.id == table.id)
            )
        ).scalar_one()
        assert db_table.status == TableStatus.EMPTY.value

        audits = (
            await verify_session.execute(
                select(AuditLog).where(AuditLog.action == AuditAction.BILL_CLOSED.value)
            )
        ).scalars().all()
        assert len(audits) == 1

    table_events = [
        json.loads(raw)
        for ch, raw in fake_redis.published
        if ch == tables_channel(tenant_id)
    ]
    assert len(table_events) == 1
    assert table_events[0]["status"] == TableStatus.EMPTY.value


@pytest.mark.asyncio
async def test_concurrent_close_bill_vs_order_transitions_zero_deadlocks_live_postgres(
    seeded_isolated_db: IsolatedTestDB,
    fake_redis: InMemoryRedis,
) -> None:
    tenant_id, users, table, item = await _load_bistro_actors(seeded_isolated_db)
    settings, order_app, billing_app = _build_live_apps(seeded_isolated_db, fake_redis)

    waiter_tok = create_access_token(
        user_id=users[UserRole.WAITER.value],
        tenant_id=tenant_id,
        role=UserRole.WAITER,
        settings=settings,
    )
    chef_tok = create_access_token(
        user_id=users[UserRole.CHEF.value],
        tenant_id=tenant_id,
        role=UserRole.CHEF,
        settings=settings,
    )
    cashier_tok = create_access_token(
        user_id=users[UserRole.CASHIER.value],
        tenant_id=tenant_id,
        role=UserRole.CASHIER,
        settings=settings,
    )

    async with AsyncClient(transport=ASGITransport(app=order_app), base_url="http://order") as oc:
        o_ready_1 = (
            await oc.post(
                "/api/v1/orders",
                headers={"Authorization": f"Bearer {waiter_tok}", "Idempotency-Key": str(uuid4())},
                json={
                    "table_id": str(table.id),
                    "items": [{"menu_item_id": str(item.id), "quantity": 1}],
                },
            )
        ).json()["order_id"]
        o_ready_2 = (
            await oc.post(
                "/api/v1/orders",
                headers={"Authorization": f"Bearer {waiter_tok}", "Idempotency-Key": str(uuid4())},
                json={
                    "table_id": str(table.id),
                    "items": [{"menu_item_id": str(item.id), "quantity": 1}],
                },
            )
        ).json()["order_id"]
        o_pending = (
            await oc.post(
                "/api/v1/orders",
                headers={"Authorization": f"Bearer {waiter_tok}", "Idempotency-Key": str(uuid4())},
                json={
                    "table_id": str(table.id),
                    "items": [{"menu_item_id": str(item.id), "quantity": 1}],
                },
            )
        ).json()["order_id"]

        for oid in (o_ready_1, o_ready_2):
            assert (
                await oc.patch(
                    f"/api/v1/orders/{oid}/ready",
                    headers={"Authorization": f"Bearer {chef_tok}"},
                )
            ).status_code == 200

    async with (
        AsyncClient(transport=ASGITransport(app=order_app), base_url="http://order") as oc,
        AsyncClient(transport=ASGITransport(app=billing_app), base_url="http://billing") as bc,
    ):
        results = await asyncio.gather(
            bc.post(
                "/api/v1/bills/close",
                headers={"Authorization": f"Bearer {cashier_tok}"},
                json={"table_id": str(table.id), "payment_method": "cash"},
            ),
            bc.post(
                "/api/v1/bills/close",
                headers={"Authorization": f"Bearer {cashier_tok}"},
                json={"table_id": str(table.id), "payment_method": "card"},
            ),
            oc.patch(
                f"/api/v1/orders/{o_ready_1}/delivered",
                headers={"Authorization": f"Bearer {waiter_tok}"},
            ),
            oc.patch(
                f"/api/v1/orders/{o_ready_2}/delivered",
                headers={"Authorization": f"Bearer {waiter_tok}"},
            ),
            oc.patch(
                f"/api/v1/orders/{o_pending}/cancel",
                headers={"Authorization": f"Bearer {waiter_tok}"},
                json={"reason": "Customer skipped side dish"},
            ),
        )

    close_r1, close_r2, deliv_r1, deliv_r2, cancel_r = results
    assert close_r1.status_code in (201, 409)
    assert close_r2.status_code in (201, 409)
    assert deliv_r1.status_code in (200, 409)
    assert deliv_r2.status_code in (200, 409)
    assert cancel_r.status_code == 200

    # No more than one close can win.
    won_closes = [r for r in (close_r1, close_r2) if r.status_code == 201]
    assert len(won_closes) <= 1

    async with seeded_isolated_db.tenant_session(tenant_id) as verify_session:
        db_orders = (
            await verify_session.execute(
                select(Order).where(Order.table_id == table.id)
            )
        ).scalars().all()
        by_id = {str(o.id): o for o in db_orders}
        assert by_id[o_pending].status == OrderStatus.CANCELLED.value
        assert by_id[o_pending].bill_id is None
        if len(won_closes) == 1:
            assert by_id[o_ready_1].status == OrderStatus.PAID.value
            assert by_id[o_ready_2].status == OrderStatus.PAID.value
            db_table = (
                await verify_session.execute(
                    select(RestaurantTable).where(RestaurantTable.id == table.id)
                )
            ).scalar_one()
            assert db_table.status == TableStatus.EMPTY.value


@pytest.mark.asyncio
async def test_concurrent_close_bill_vs_new_orders_preserves_awaiting_order_state(
    seeded_isolated_db: IsolatedTestDB,
    fake_redis: InMemoryRedis,
) -> None:
    tenant_id, users, table, item = await _load_bistro_actors(seeded_isolated_db)
    settings, order_app, billing_app = _build_live_apps(seeded_isolated_db, fake_redis)

    waiter_tok = create_access_token(
        user_id=users[UserRole.WAITER.value],
        tenant_id=tenant_id,
        role=UserRole.WAITER,
        settings=settings,
    )
    chef_tok = create_access_token(
        user_id=users[UserRole.CHEF.value],
        tenant_id=tenant_id,
        role=UserRole.CHEF,
        settings=settings,
    )
    cashier_tok = create_access_token(
        user_id=users[UserRole.CASHIER.value],
        tenant_id=tenant_id,
        role=UserRole.CASHIER,
        settings=settings,
    )
    qr_tok = create_qr_token(
        tenant_id=tenant_id,
        table_id=table.id,
        table_number=table.table_number,
        qr_version=table.qr_version,
        settings=settings,
    )

    async with AsyncClient(transport=ASGITransport(app=order_app), base_url="http://order") as oc:
        initial_order_id = (
            await oc.post(
                "/api/v1/orders",
                headers={"Authorization": f"Bearer {waiter_tok}", "Idempotency-Key": str(uuid4())},
                json={
                    "table_id": str(table.id),
                    "items": [{"menu_item_id": str(item.id), "quantity": 1}],
                },
            )
        ).json()["order_id"]
        assert (
            await oc.patch(
                f"/api/v1/orders/{initial_order_id}/ready",
                headers={"Authorization": f"Bearer {chef_tok}"},
            )
        ).status_code == 200

    async with (
        AsyncClient(transport=ASGITransport(app=order_app), base_url="http://order") as oc,
        AsyncClient(transport=ASGITransport(app=billing_app), base_url="http://billing") as bc,
    ):
        close_res, waiter_new_res, qr_new_res = await asyncio.gather(
            bc.post(
                "/api/v1/bills/close",
                headers={"Authorization": f"Bearer {cashier_tok}"},
                json={"table_id": str(table.id), "payment_method": "card"},
            ),
            oc.post(
                "/api/v1/orders",
                headers={"Authorization": f"Bearer {waiter_tok}", "Idempotency-Key": str(uuid4())},
                json={
                    "table_id": str(table.id),
                    "items": [{"menu_item_id": str(item.id), "quantity": 1}],
                },
            ),
            oc.post(
                f"/api/v1/qr/{qr_tok}/orders",
                headers={"Idempotency-Key": str(uuid4())},
                json={"items": [{"menu_item_id": str(item.id), "quantity": 1}]},
            ),
        )

    assert waiter_new_res.status_code == 201
    assert qr_new_res.status_code == 201
    assert close_res.status_code in (201, 409)

    async with seeded_isolated_db.tenant_session(tenant_id) as verify_session:
        db_table = (
            await verify_session.execute(
                select(RestaurantTable).where(RestaurantTable.id == table.id)
            )
        ).scalar_one()
        # New pending orders arrived concurrently, so table must NEVER be left `empty`.
        assert db_table.status == TableStatus.AWAITING_ORDER.value

        new_ids = {
            UUID(waiter_new_res.json()["order_id"]),
            UUID(qr_new_res.json()["order_id"]),
        }
        new_orders = (
            await verify_session.execute(select(Order).where(Order.id.in_(new_ids)))
        ).scalars().all()
        assert len(new_orders) == 2
        for new_order in new_orders:
            assert new_order.status == OrderStatus.PENDING.value
            assert new_order.bill_id is None
