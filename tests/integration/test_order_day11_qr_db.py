"""Live PostgreSQL 16 + RLS integration tests for Day 11 Customer QR Self-Ordering."""

from __future__ import annotations

import json
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis, IsolatedTestDB
from tests.integration.test_order_day07_idempotency_db import _load_order_modules
from tests.unit.test_order_day11_qr import (
    EXPECTED_INVALID_QR_DETAIL,
    _load_menu_item_out_schema,
)

from shared.audit import AuditAction
from shared.models import (
    AuditLog,
    MenuItem,
    Order,
    OrderSource,
    OrderStatus,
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
from shared.security import create_access_token, create_qr_token


async def _load_tenant_context(
    seeded_isolated_db: IsolatedTestDB,
    slug: str,
) -> tuple[UUID, dict[str, UUID], list[RestaurantTable], list[MenuItem]]:
    async with seeded_isolated_db.admin_session_factory() as admin_session:
        tenant = (
            await admin_session.execute(select(Tenant).where(Tenant.slug == slug))
        ).scalar_one()

    async with seeded_isolated_db.tenant_session(tenant.id) as session:
        users = (await session.execute(select(User))).scalars().all()
        user_by_role = {user.role: user.id for user in users}
        tables = list(
            (
                await session.execute(
                    select(RestaurantTable).order_by(RestaurantTable.table_number.asc())
                )
            )
            .scalars()
            .all()
        )
        items = list(
            (
                await session.execute(
                    select(MenuItem).order_by(MenuItem.category.asc(), MenuItem.name.asc())
                )
            )
            .scalars()
            .all()
        )
        assert len(tables) >= 2 and len(items) >= 2
        for tbl in tables:
            tbl.status = TableStatus.EMPTY.value

    return tenant.id, user_by_role, tables, items


@pytest.mark.asyncio
async def test_qr_menu_order_poll_and_rls_isolation_live_postgres(
    seeded_isolated_db: IsolatedTestDB,
    fake_redis: InMemoryRedis,
) -> None:
    menu_item_out_cls = _load_menu_item_out_schema()
    config_mod, main_mod = _load_order_modules()
    settings = config_mod.OrderServiceSettings(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )

    bistro_id, bistro_users, bistro_tables, bistro_items = await _load_tenant_context(
        seeded_isolated_db,
        "bistro-istanbul",
    )
    aegean_id, _, aegean_tables, aegean_items = await _load_tenant_context(
        seeded_isolated_db,
        "aegean-kitchen",
    )

    table_1, table_2 = bistro_tables[0], bistro_tables[1]
    aegean_table_1 = aegean_tables[0]
    in_stock_item = next(item for item in bistro_items if item.is_available and item.stock_qty >= 5)
    starting_stock = in_stock_item.stock_qty
    sold_out_item = next(item for item in bistro_items if item.id != in_stock_item.id)

    async with seeded_isolated_db.tenant_session(bistro_id) as session:
        db_sold_out = (
            await session.execute(select(MenuItem).where(MenuItem.id == sold_out_item.id))
        ).scalar_one()
        db_sold_out.stock_qty = 0

    t1_token = create_qr_token(
        tenant_id=bistro_id,
        table_id=table_1.id,
        table_number=table_1.table_number,
        qr_version=table_1.qr_version,
        settings=settings,
    )
    t2_token = create_qr_token(
        tenant_id=bistro_id,
        table_id=table_2.id,
        table_number=table_2.table_number,
        qr_version=table_2.qr_version,
        settings=settings,
    )
    aegean_token = create_qr_token(
        tenant_id=aegean_id,
        table_id=aegean_table_1.id,
        table_number=aegean_table_1.table_number,
        qr_version=aegean_table_1.qr_version,
        settings=settings,
    )
    chef_tok = create_access_token(
        user_id=bistro_users[UserRole.CHEF.value],
        tenant_id=bistro_id,
        role=UserRole.CHEF,
        settings=settings,
    )

    app = main_mod.create_app(
        settings,
        redis_client=fake_redis,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 1. Menu fetch populates cache in menu-stock-service shape while hiding stock_qty
        menu_res = await client.get(f"/api/v1/qr/{t1_token}/menu")
        assert menu_res.status_code == 200
        menu_body = menu_res.json()
        assert menu_body["tenant_name"] == "Bistro Istanbul"
        assert menu_body["table_id"] == str(table_1.id)
        for item_out in menu_body["items"]:
            assert "stock_qty" not in item_out
            assert "is_available" not in item_out
        sold_entry = next(i for i in menu_body["items"] if i["id"] == str(sold_out_item.id))
        assert sold_entry["is_sold_out"] is True

        cached_raw = fake_redis.store.get(menu_cache_key(bistro_id))
        assert cached_raw is not None
        for entry in json.loads(cached_raw):
            menu_item_out_cls.model_validate(entry)

        # 2. Submit QR order
        idem_key = str(uuid4())
        order_res = await client.post(
            f"/api/v1/qr/{t1_token}/orders",
            headers={"Idempotency-Key": idem_key},
            json={
                "items": [
                    {"menu_item_id": str(in_stock_item.id), "quantity": 2, "notes": "No onions"}
                ]
            },
        )
        assert order_res.status_code == 201
        order_body = order_res.json()
        order_id = UUID(order_body["order_id"])
        assert order_body["source"] == OrderSource.QR.value
        assert order_body["message"] == "Your order has been sent to the kitchen"
        assert menu_cache_key(bistro_id) not in fake_redis.store

        # 3. Replay & Conflict
        replay_res = await client.post(
            f"/api/v1/qr/{t1_token}/orders",
            headers={"Idempotency-Key": idem_key},
            json={
                "items": [
                    {"menu_item_id": str(in_stock_item.id), "quantity": 2, "notes": "No onions"}
                ]
            },
        )
        assert replay_res.status_code == 201
        assert replay_res.json()["order_id"] == str(order_id)

        conflict_res = await client.post(
            f"/api/v1/qr/{t1_token}/orders",
            headers={"Idempotency-Key": idem_key},
            json={"items": [{"menu_item_id": str(in_stock_item.id), "quantity": 1}]},
        )
        assert conflict_res.status_code == 409

        # 4. Sold-out rollback on multi-item cart
        sold_out_res = await client.post(
            f"/api/v1/qr/{t1_token}/orders",
            headers={"Idempotency-Key": str(uuid4())},
            json={
                "items": [
                    {"menu_item_id": str(in_stock_item.id), "quantity": 2},
                    {"menu_item_id": str(sold_out_item.id), "quantity": 1},
                ]
            },
        )
        assert sold_out_res.status_code == 400
        assert sold_out_res.json() == {
            "detail": "This item is currently sold out",
            "menu_item_id": str(sold_out_item.id),
        }

        # 5. Customer status poll before & after Chef preparing transition
        poll_pending = await client.get(f"/api/v1/qr/{t1_token}/orders/{order_id}")
        assert poll_pending.status_code == 200
        assert poll_pending.json()["status"] == OrderStatus.PENDING.value

        prep_res = await client.patch(
            f"/api/v1/orders/{order_id}/preparing",
            headers={"Authorization": f"Bearer {chef_tok}"},
        )
        assert prep_res.status_code == 200

        poll_preparing = await client.get(f"/api/v1/qr/{t1_token}/orders/{order_id}")
        assert poll_preparing.status_code == 200
        assert poll_preparing.json()["status"] == OrderStatus.PREPARING.value

        # 6. Strict scoping & RLS isolation across tables & tenants
        other_table_poll = await client.get(f"/api/v1/qr/{t2_token}/orders/{order_id}")
        assert other_table_poll.status_code == 404

        cross_tenant_poll = await client.get(f"/api/v1/qr/{aegean_token}/orders/{order_id}")
        assert cross_tenant_poll.status_code == 404

        aegean_menu_res = await client.get(f"/api/v1/qr/{aegean_token}/menu")
        assert aegean_menu_res.status_code == 200
        aegean_menu_ids = {item["id"] for item in aegean_menu_res.json()["items"]}
        assert aegean_menu_ids == {str(item.id) for item in aegean_items}
        assert str(in_stock_item.id) not in aegean_menu_ids

    # Verify DB persistence under RLS
    async with seeded_isolated_db.tenant_session(bistro_id) as verify_session:
        db_order = (
            await verify_session.execute(select(Order).where(Order.id == order_id))
        ).scalar_one()
        assert db_order.source == OrderSource.QR.value
        assert db_order.created_by_user_id is None
        db_table = (
            await verify_session.execute(
                select(RestaurantTable).where(RestaurantTable.id == table_1.id)
            )
        ).scalar_one()
        assert db_table.status == TableStatus.AWAITING_ORDER.value
        db_item = (
            await verify_session.execute(select(MenuItem).where(MenuItem.id == in_stock_item.id))
        ).scalar_one()
        assert db_item.stock_qty == starting_stock - 2
        audit = (
            await verify_session.execute(
                select(AuditLog).where(
                    AuditLog.entity_id == order_id,
                    AuditLog.action == AuditAction.ORDER_CREATED.value,
                )
            )
        ).scalar_one()
        assert audit.user_id is None
        assert audit.metadata_json["source"] == "qr"

    assert len(fake_redis.queues[STOCK_DEDUCTION_QUEUE]) == 1
    events = [(ch, json.loads(raw)["event"]) for ch, raw in fake_redis.published]
    assert (kds_channel(bistro_id), "new_order") in events
    assert (tables_channel(bistro_id), "table_status_changed") in events


@pytest.mark.asyncio
async def test_qr_rotation_and_rate_limiting_live_postgres(
    seeded_isolated_db: IsolatedTestDB,
    fake_redis: InMemoryRedis,
) -> None:
    config_mod, main_mod = _load_order_modules()
    settings = config_mod.OrderServiceSettings(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
        qr_order_rate_limit_max_requests=2,
        qr_order_rate_limit_window_seconds=30,
    )
    bistro_id, _, bistro_tables, bistro_items = await _load_tenant_context(
        seeded_isolated_db,
        "bistro-istanbul",
    )
    table = bistro_tables[0]
    in_stock_item = next(item for item in bistro_items if item.is_available and item.stock_qty >= 5)

    old_token = create_qr_token(
        tenant_id=bistro_id,
        table_id=table.id,
        table_number=table.table_number,
        qr_version=table.qr_version,
        settings=settings,
    )

    # Rotate qr_version in PostgreSQL
    async with seeded_isolated_db.tenant_session(bistro_id) as session:
        db_table = (
            await session.execute(select(RestaurantTable).where(RestaurantTable.id == table.id))
        ).scalar_one()
        db_table.qr_version += 1
        new_qr_version = db_table.qr_version

    rotated_token = create_qr_token(
        tenant_id=bistro_id,
        table_id=table.id,
        table_number=table.table_number,
        qr_version=new_qr_version,
        settings=settings,
    )

    app = main_mod.create_app(
        settings,
        redis_client=fake_redis,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        old_menu = await client.get(f"/api/v1/qr/{old_token}/menu")
        assert old_menu.status_code == 401
        assert old_menu.json() == {"detail": EXPECTED_INVALID_QR_DETAIL}

        old_order = await client.post(
            f"/api/v1/qr/{old_token}/orders",
            headers={"Idempotency-Key": str(uuid4())},
            json={"items": [{"menu_item_id": str(in_stock_item.id), "quantity": 1}]},
        )
        assert old_order.status_code == 401

        new_menu = await client.get(f"/api/v1/qr/{rotated_token}/menu")
        assert new_menu.status_code == 200

        for _ in range(2):
            ok_order = await client.post(
                f"/api/v1/qr/{rotated_token}/orders",
                headers={"Idempotency-Key": str(uuid4()), "X-Forwarded-For": "198.51.100.7"},
                json={"items": [{"menu_item_id": str(in_stock_item.id), "quantity": 1}]},
            )
            assert ok_order.status_code == 201

        blocked_order = await client.post(
            f"/api/v1/qr/{rotated_token}/orders",
            headers={"Idempotency-Key": str(uuid4()), "X-Forwarded-For": "198.51.100.7"},
            json={"items": [{"menu_item_id": str(in_stock_item.id), "quantity": 1}]},
        )
        assert blocked_order.status_code == 429
        assert int(blocked_order.headers["Retry-After"]) == 30
