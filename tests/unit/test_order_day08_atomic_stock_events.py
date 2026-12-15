"""Unit tests for Day 08 atomic stock reservation, rollback, table status, audit, & Redis events."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis
from tests.unit.test_order_day07_idempotency import (
    _InMemoryOrderSession,
    _load_order_app_modules,
)

from shared.audit import AuditAction
from shared.models import MenuItem, RestaurantTable, TableStatus, Tenant, UserRole
from shared.redis_client import (
    STOCK_DEDUCTION_QUEUE,
    kds_channel,
    menu_cache_key,
    tables_channel,
)
from shared.security import create_access_token


@pytest.mark.asyncio
async def test_order_creation_atomic_stock_table_transition_audit_and_redis_events() -> None:
    config_mod, main_mod = _load_order_app_modules()
    settings = config_mod.OrderServiceSettings(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    now = datetime.now(UTC)
    tenant = Tenant(id=uuid4(), slug="bistro", name="Bistro", currency="TRY", is_active=True)
    table = RestaurantTable(
        id=uuid4(),
        tenant_id=tenant.id,
        table_number=7,
        name="Table 7",
        capacity=4,
        status=TableStatus.EMPTY.value,
        qr_version=1,
    )
    low_id = UUID("00000000-0000-4000-8000-000000000001")
    high_id = UUID("ffffffff-ffff-4fff-8fff-ffffffffffff")

    kebap = MenuItem(
        id=low_id,
        tenant_id=tenant.id,
        name="Adana Kebap",
        category="Main Course",
        price=Decimal("180.00"),
        stock_qty=10,
        is_available=True,
        created_at=now,
        updated_at=now,
    )
    ayran = MenuItem(
        id=high_id,
        tenant_id=tenant.id,
        name="Ayran",
        category="Drink",
        price=Decimal("30.00"),
        stock_qty=25,
        is_available=True,
        created_at=now,
        updated_at=now,
    )

    fake_redis = InMemoryRedis()
    await fake_redis.set(menu_cache_key(tenant.id), json.dumps([{"id": str(low_id)}]), ex=300)

    session = _InMemoryOrderSession([tenant], [table], [kebap, ayran])
    app = main_mod.create_app(
        settings,
        redis_client=fake_redis,
        db_session_factory=lambda: session,
    )

    waiter_id = uuid4()
    token = create_access_token(
        user_id=waiter_id,
        tenant_id=tenant.id,
        role=UserRole.WAITER,
        settings=settings,
    )
    idem_key = str(uuid4())

    # Send items in descending UUID order with split lines for `low_id` to verify
    # deterministic ascending reservation order and aggregated stock job payload.
    payload = {
        "table_id": str(table.id),
        "items": [
            {"menu_item_id": str(high_id), "quantity": 2},
            {"menu_item_id": str(low_id), "quantity": 2, "notes": "Extra spicy"},
            {"menu_item_id": str(low_id), "quantity": 1, "notes": "No onions"},
        ],
    }

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/v1/orders",
            headers={"Authorization": f"Bearer {token}", "Idempotency-Key": idem_key},
            json=payload,
        )

    assert response.status_code == 201
    body = response.json()
    order_id = body["order_id"]

    # Deadlock prevention: SQL stock reservations ran strictly low_id -> high_id.
    assert session.stock_update_order == [low_id, high_id]
    assert kebap.stock_qty == 7
    assert ayran.stock_qty == 23
    assert table.status == TableStatus.AWAITING_ORDER.value

    # Audit trail persisted inside the same transaction.
    assert len(session.audit_logs) == 1
    audit_entry = session.audit_logs[0]
    assert audit_entry["action"] == AuditAction.ORDER_CREATED.value
    assert audit_entry["tenant_id"] == str(tenant.id)
    assert audit_entry["user_id"] == str(waiter_id)
    assert audit_entry["entity_type"] == "order"
    assert audit_entry["entity_id"] == order_id
    audit_meta = json.loads(audit_entry["metadata"])
    assert audit_meta["table_id"] == str(table.id)
    assert audit_meta["table_number"] == 7
    assert audit_meta["source"] == "waiter"
    assert audit_meta["item_count"] == 3
    assert audit_meta["subtotal"] == "600.00"

    # Menu cache invalidated so subsequent reads see updated stock_qty.
    assert await fake_redis.get(menu_cache_key(tenant.id)) is None

    # Exact Redis Pub/Sub payloads on tenant:{id}:kds and tenant:{id}:tables (§5.7).
    assert len(fake_redis.published) == 2
    published_by_channel = {channel: json.loads(raw) for channel, raw in fake_redis.published}

    kds_event = published_by_channel[kds_channel(tenant.id)]
    assert kds_event["event"] == "new_order"
    assert kds_event["tenant_id"] == str(tenant.id)
    assert kds_event["order_id"] == order_id
    assert kds_event["table_id"] == str(table.id)
    assert kds_event["table_number"] == 7
    assert kds_event["table_name"] == "Table 7"
    assert kds_event["source"] == "waiter"
    assert kds_event["status"] == "pending"
    assert kds_event["created_at"].endswith("Z")
    assert kds_event["items"] == [
        {"menu_item_id": str(high_id), "name": "Ayran", "quantity": 2, "notes": None},
        {
            "menu_item_id": str(low_id),
            "name": "Adana Kebap",
            "quantity": 2,
            "notes": "Extra spicy",
        },
        {
            "menu_item_id": str(low_id),
            "name": "Adana Kebap",
            "quantity": 1,
            "notes": "No onions",
        },
    ]

    table_event = published_by_channel[tables_channel(tenant.id)]
    assert table_event["event"] == "table_status_changed"
    assert table_event["tenant_id"] == str(tenant.id)
    assert table_event["table_id"] == str(table.id)
    assert table_event["table_number"] == 7
    assert table_event["status"] == "awaiting_order"
    assert table_event["timestamp"].endswith("Z")

    # Exact deduplicated stock deduction worker job on queue:stock_deduction (§5.8).
    queue_items = fake_redis.queues[STOCK_DEDUCTION_QUEUE]
    assert len(queue_items) == 1
    job = json.loads(queue_items[0])
    assert UUID(job["job_id"])
    assert job["tenant_id"] == str(tenant.id)
    assert job["order_id"] == order_id
    assert job["attempt"] == 1
    assert job["created_at"].endswith("Z")
    assert job["items"] == [
        {"menu_item_id": str(low_id), "quantity": 3, "remaining_stock": 7},
        {"menu_item_id": str(high_id), "quantity": 2, "remaining_stock": 23},
    ]


@pytest.mark.asyncio
async def test_partial_stock_failure_rolls_back_all_decrements_and_emits_no_events() -> None:
    config_mod, main_mod = _load_order_app_modules()
    settings = config_mod.OrderServiceSettings(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    now = datetime.now(UTC)
    tenant = Tenant(id=uuid4(), slug="bistro", name="Bistro", currency="TRY", is_active=True)
    table = RestaurantTable(
        id=uuid4(),
        tenant_id=tenant.id,
        table_number=3,
        name="Table 3",
        capacity=2,
        status=TableStatus.EMPTY.value,
        qr_version=1,
    )
    low_id = UUID("00000000-0000-4000-8000-000000000001")
    high_id = UUID("ffffffff-ffff-4fff-8fff-ffffffffffff")

    first_item = MenuItem(
        id=low_id,
        tenant_id=tenant.id,
        name="Lentil Soup",
        category="Soup",
        price=Decimal("80.00"),
        stock_qty=5,
        is_available=True,
        created_at=now,
        updated_at=now,
    )
    scarce_item = MenuItem(
        id=high_id,
        tenant_id=tenant.id,
        name="Baklava",
        category="Dessert",
        price=Decimal("140.00"),
        stock_qty=1,
        is_available=True,
        created_at=now,
        updated_at=now,
    )

    fake_redis = InMemoryRedis()
    await fake_redis.set(menu_cache_key(tenant.id), "cached-menu", ex=300)

    session = _InMemoryOrderSession([tenant], [table], [first_item, scarce_item])
    app = main_mod.create_app(
        settings,
        redis_client=fake_redis,
        db_session_factory=lambda: session,
    )
    token = create_access_token(
        user_id=uuid4(),
        tenant_id=tenant.id,
        role=UserRole.WAITER,
        settings=settings,
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/v1/orders",
            headers={"Authorization": f"Bearer {token}", "Idempotency-Key": str(uuid4())},
            json={
                "table_id": str(table.id),
                "items": [
                    {"menu_item_id": str(low_id), "quantity": 2},
                    {"menu_item_id": str(high_id), "quantity": 2},
                ],
            },
        )

    assert response.status_code == 400
    assert response.json() == {
        "detail": "This item is currently sold out",
        "menu_item_id": str(high_id),
    }
    # First item's stock decrement must be rolled back completely.
    assert first_item.stock_qty == 5
    assert scarce_item.stock_qty == 1
    assert table.status == TableStatus.EMPTY.value
    assert session.orders == []
    assert session.order_items == []
    assert session.idempotency_keys == []
    assert session.audit_logs == []
    assert fake_redis.published == []
    assert fake_redis.queues == {}
    assert await fake_redis.get(menu_cache_key(tenant.id)) == "cached-menu"


@pytest.mark.asyncio
async def test_idempotent_replay_does_not_re_decrement_stock_or_duplicate_events() -> None:
    config_mod, main_mod = _load_order_app_modules()
    settings = config_mod.OrderServiceSettings(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    now = datetime.now(UTC)
    tenant = Tenant(id=uuid4(), slug="bistro", name="Bistro", currency="TRY", is_active=True)
    table = RestaurantTable(
        id=uuid4(),
        tenant_id=tenant.id,
        table_number=9,
        name="Table 9",
        capacity=4,
        status=TableStatus.EMPTY.value,
        qr_version=1,
    )
    dish = MenuItem(
        id=uuid4(),
        tenant_id=tenant.id,
        name="Grilled Chicken",
        category="Main Course",
        price=Decimal("210.00"),
        stock_qty=4,
        is_available=True,
        created_at=now,
        updated_at=now,
    )

    fake_redis = InMemoryRedis()
    session = _InMemoryOrderSession([tenant], [table], [dish])
    app = main_mod.create_app(
        settings,
        redis_client=fake_redis,
        db_session_factory=lambda: session,
    )
    token = create_access_token(
        user_id=uuid4(),
        tenant_id=tenant.id,
        role=UserRole.WAITER,
        settings=settings,
    )
    idem_key = str(uuid4())
    payload = {
        "table_id": str(table.id),
        "items": [{"menu_item_id": str(dish.id), "quantity": 2}],
    }

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        first = await client.post(
            "/api/v1/orders",
            headers={"Authorization": f"Bearer {token}", "Idempotency-Key": idem_key},
            json=payload,
        )
        replay = await client.post(
            "/api/v1/orders",
            headers={"Authorization": f"Bearer {token}", "Idempotency-Key": idem_key},
            json=payload,
        )

    assert first.status_code == 201
    assert replay.status_code == 201
    assert replay.json() == first.json()
    assert dish.stock_qty == 2
    assert len(session.orders) == 1
    assert len(session.audit_logs) == 1
    assert len(fake_redis.published) == 2
    assert len(fake_redis.queues[STOCK_DEDUCTION_QUEUE]) == 1
