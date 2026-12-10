"""Offline unit tests for Day 08 concurrency, deadlock prevention, and dual-service loading."""

from __future__ import annotations

import asyncio
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis
from tests.integration.test_concurrent_stock_and_rls import (
    ATOMIC_STOCK_RESERVE_SQL,
    has_post_orders_route,
    load_service_modules,
    sort_reservation_items,
)


def test_load_menu_and_order_apps_coexist_without_route_collision(
    fake_redis: InMemoryRedis,
) -> None:
    menu_settings_cls, create_menu_app = load_service_modules(
        "menu-stock-service",
        "MenuStockServiceSettings",
    )
    order_settings_cls, create_order_app = load_service_modules(
        "order-service",
        "OrderServiceSettings",
    )

    menu_app = create_menu_app(
        menu_settings_cls(
            jwt_secret_key=TEST_JWT_SECRET,
            qr_token_secret_key=TEST_QR_SECRET,
        ),
        redis_client=fake_redis,
    )
    order_app = create_order_app(
        order_settings_cls(
            jwt_secret_key=TEST_JWT_SECRET,
            qr_token_secret_key=TEST_QR_SECRET,
        ),
        redis_client=fake_redis,
    )

    menu_paths = set(menu_app.openapi().get("paths", {}).keys())
    order_paths = set(order_app.openapi().get("paths", {}).keys())
    assert "/api/v1/menu/healthz" in menu_paths
    assert "/api/v1/tables" in menu_paths
    assert "/api/v1/orders/healthz" in order_paths
    assert "/api/v1/tables" not in order_paths
    assert isinstance(has_post_orders_route(order_app), bool)

    with TestClient(menu_app) as menu_client, TestClient(order_app) as order_client:
        menu_health = menu_client.get("/api/v1/menu/healthz")
        order_health = order_client.get("/api/v1/orders/healthz")
        assert menu_health.status_code == 200
        assert menu_health.json() == {"status": "ok", "service": "menu-stock-service"}
        assert order_health.status_code == 200
        assert order_health.json() == {"status": "ok", "service": "order-service"}


def test_sort_reservation_items_aggregates_and_orders_for_deadlock_prevention() -> None:
    id_high = UUID("ffffffff-ffff-4fff-8fff-ffffffffffff")
    id_mid = UUID("88888888-8888-4888-8888-888888888888")
    id_low = UUID("11111111-1111-4111-8111-111111111111")

    forward = sort_reservation_items([(id_low, 1), (id_high, 2), (id_mid, 1), (id_low, 3)])
    reverse = sort_reservation_items([(id_low, 2), (id_mid, 1), (id_high, 2), (id_low, 2)])

    expected = [(id_low, 4), (id_mid, 1), (id_high, 2)]
    assert forward == expected
    assert reverse == expected

    with pytest.raises(ValueError, match="Reservation quantity"):
        sort_reservation_items([(id_low, 0)])


def test_atomic_stock_reserve_sql_matches_api_contract_section_5_3() -> None:
    normalized = " ".join(ATOMIC_STOCK_RESERVE_SQL.text.split())
    assert "UPDATE menu_items" in normalized
    assert "stock_qty = stock_qty - :qty" in normalized
    assert "tenant_id = :tenant_id" in normalized
    assert "is_available = TRUE" in normalized
    assert "stock_qty >= :qty" in normalized
    assert "RETURNING id, name, price, stock_qty" in normalized


@pytest.mark.asyncio
async def test_concurrent_stock_reservation_invariant_exact_single_winner_and_rls() -> None:
    tenant_a = uuid4()
    tenant_b = uuid4()
    item_id = uuid4()
    row_lock = asyncio.Lock()
    db_row = {
        "id": item_id,
        "tenant_id": tenant_a,
        "is_available": True,
        "stock_qty": 1,
    }

    async def _atomic_reserve_sim(
        *,
        rls_tenant_id: UUID,
        param_tenant_id: UUID,
        qty: int,
    ) -> int | None:
        async with row_lock:
            # Mirror PostgreSQL RLS USING/WITH CHECK + atomic conditional WHERE clause.
            if db_row["tenant_id"] != rls_tenant_id:
                return None
            if (
                db_row["id"] != item_id
                or db_row["tenant_id"] != param_tenant_id
                or not db_row["is_available"]
                or db_row["stock_qty"] < qty
            ):
                return None
            db_row["stock_qty"] -= qty
            return int(db_row["stock_qty"])

    barrier = asyncio.Barrier(25)

    async def _contender(rls_tid: UUID, param_tid: UUID) -> int | None:
        await barrier.wait()
        return await _atomic_reserve_sim(
            rls_tenant_id=rls_tid,
            param_tenant_id=param_tid,
            qty=1,
        )

    outcomes = await asyncio.gather(
        *[_contender(tenant_a, tenant_a) for _ in range(20)],
        *[_contender(tenant_b, tenant_b) for _ in range(3)],
        *[_contender(tenant_b, tenant_a) for _ in range(2)],
    )
    a_outcomes = outcomes[:20]
    b_outcomes = outcomes[20:]

    assert a_outcomes.count(0) == 1
    assert a_outcomes.count(None) == 19
    assert b_outcomes == [None] * 5
    assert db_row["stock_qty"] == 0
