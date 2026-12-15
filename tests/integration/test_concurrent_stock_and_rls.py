"""Day 08 concurrent stock-depletion and PostgreSQL RLS integration tests.

Targets `menu-stock-service` and `order-service` running against an isolated
Alembic-migrated PostgreSQL 16 database under the least-privilege
`restaurant_app` (`NOSUPERUSER NOBYPASSRLS`) role (`FR-1`, `FR-5`, `FR-6`,
`NFR-4`, `NFR-8`, `NFR-11`).
"""

from __future__ import annotations

import asyncio
import importlib
import sys
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis, IsolatedTestDB

from shared.audit import AuditAction
from shared.models import (
    AuditLog,
    MenuItem,
    Order,
    RestaurantTable,
    StockLedger,
    Tenant,
    User,
    UserRole,
)
from shared.redis_client import menu_cache_key
from shared.security import create_access_token

ROOT_DIR = Path(__file__).resolve().parents[2]

# Exact conditional SQL contract from docs/api-contract.md §5.3.
ATOMIC_STOCK_RESERVE_SQL = text(
    """
    UPDATE menu_items
    SET stock_qty = stock_qty - :qty,
        updated_at = NOW()
    WHERE id = :item_id
      AND tenant_id = :tenant_id
      AND is_available = TRUE
      AND stock_qty >= :qty
    RETURNING id, name, price, stock_qty
    """
)


class _InsufficientStockError(Exception):
    """Internal rollback signal when any item in a multi-item reservation lacks stock."""


@dataclass(frozen=True, slots=True)
class _SeededContext:
    bistro_id: UUID
    aegean_id: UUID
    bistro_mgr_id: UUID
    bistro_waiter_id: UUID
    aegean_mgr_id: UUID
    aegean_waiter_id: UUID
    bistro_item_1_id: UUID
    bistro_item_2_id: UUID
    aegean_item_id: UUID
    bistro_table_id: UUID
    aegean_table_id: UUID


def sort_reservation_items(items: Sequence[tuple[UUID, int]]) -> list[tuple[UUID, int]]:
    """Aggregate duplicate menu items and sort ascending by UUID to prevent deadlocks (§5.3)."""
    aggregated: dict[UUID, int] = defaultdict(int)
    for menu_item_id, quantity in items:
        if quantity < 1:
            raise ValueError(f"Reservation quantity must be >= 1, got {quantity}.")
        aggregated[menu_item_id] += quantity
    return sorted(aggregated.items(), key=lambda pair: str(pair[0]))


def load_service_modules(
    service_dir: str,
    settings_cls_name: str,
) -> tuple[type[Any], Callable[..., FastAPI]]:
    """Load a microservice's settings class and `create_app` without `app.*` cache collisions."""
    service_path = str(ROOT_DIR / "services" / service_dir)
    for name in [k for k in sys.modules if k == "app" or k.startswith("app.")]:
        sys.modules.pop(name, None)
    sys.path.insert(0, service_path)
    try:
        config_mod = importlib.import_module("app.config")
        main_mod = importlib.import_module("app.main")
        return getattr(config_mod, settings_cls_name), main_mod.create_app
    finally:
        if sys.path and sys.path[0] == service_path:
            sys.path.pop(0)


def has_post_orders_route(app: FastAPI) -> bool:
    """Return True once `order-service` mounts `POST /api/v1/orders`."""
    schema_paths = app.openapi().get("paths", {})
    orders_ops = schema_paths.get("/api/v1/orders", {})
    if "post" in {method.lower() for method in orders_ops}:
        return True
    return any(
        getattr(route, "path", None) == "/api/v1/orders"
        and "POST" in (getattr(route, "methods", None) or set())
        for route in app.routes
    )


async def _load_seeded_context(db: IsolatedTestDB) -> _SeededContext:
    async with db.admin_session_factory() as admin_session:
        tenants = (await admin_session.execute(select(Tenant))).scalars().all()
        by_slug = {tenant.slug: tenant for tenant in tenants}
        bistro = by_slug["bistro-istanbul"]
        aegean = by_slug["aegean-kitchen"]

    async with db.tenant_session(bistro.id) as session_a:
        users_a = (await session_a.execute(select(User))).scalars().all()
        bistro_mgr = next(u for u in users_a if u.role == UserRole.MANAGER.value)
        bistro_waiter = next(u for u in users_a if u.role == UserRole.WAITER.value)
        items_a = (
            await session_a.execute(
                select(MenuItem)
                .where(MenuItem.is_available.is_(True), MenuItem.stock_qty > 0)
                .order_by(MenuItem.name.asc())
            )
        ).scalars().all()
        table_a = (
            await session_a.execute(
                select(RestaurantTable).order_by(RestaurantTable.table_number.asc())
            )
        ).scalars().first()
        assert len(items_a) >= 2
        assert table_a is not None

    async with db.tenant_session(aegean.id) as session_b:
        users_b = (await session_b.execute(select(User))).scalars().all()
        aegean_mgr = next(u for u in users_b if u.role == UserRole.MANAGER.value)
        aegean_waiter = next(u for u in users_b if u.role == UserRole.WAITER.value)
        item_b = (
            await session_b.execute(
                select(MenuItem)
                .where(MenuItem.is_available.is_(True), MenuItem.stock_qty > 0)
                .order_by(MenuItem.name.asc())
            )
        ).scalars().first()
        table_b = (
            await session_b.execute(
                select(RestaurantTable).order_by(RestaurantTable.table_number.asc())
            )
        ).scalars().first()
        assert item_b is not None
        assert table_b is not None

    return _SeededContext(
        bistro_id=bistro.id,
        aegean_id=aegean.id,
        bistro_mgr_id=bistro_mgr.id,
        bistro_waiter_id=bistro_waiter.id,
        aegean_mgr_id=aegean_mgr.id,
        aegean_waiter_id=aegean_waiter.id,
        bistro_item_1_id=items_a[0].id,
        bistro_item_2_id=items_a[1].id,
        aegean_item_id=item_b.id,
        bistro_table_id=table_a.id,
        aegean_table_id=table_b.id,
    )


def _auth_headers(
    *,
    user_id: UUID,
    tenant_id: UUID,
    role: UserRole,
    settings: Any,
) -> dict[str, str]:
    token = create_access_token(
        user_id=user_id,
        tenant_id=tenant_id,
        role=role,
        settings=settings,
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_menu_stock_service_concurrent_updates_and_cross_tenant_rls(
    seeded_isolated_db: IsolatedTestDB,
    fake_redis: InMemoryRedis,
) -> None:
    ctx = await _load_seeded_context(seeded_isolated_db)
    menu_settings_cls, create_menu_app = load_service_modules(
        "menu-stock-service",
        "MenuStockServiceSettings",
    )
    menu_settings = menu_settings_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    menu_app = create_menu_app(
        menu_settings,
        redis_client=fake_redis,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )

    bistro_mgr_headers = _auth_headers(
        user_id=ctx.bistro_mgr_id,
        tenant_id=ctx.bistro_id,
        role=UserRole.MANAGER,
        settings=menu_settings,
    )
    aegean_mgr_headers = _auth_headers(
        user_id=ctx.aegean_mgr_id,
        tenant_id=ctx.aegean_id,
        role=UserRole.MANAGER,
        settings=menu_settings,
    )

    transport = ASGITransport(app=menu_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Warm Tenant A Redis menu cache first.
        warm_res = await client.get("/api/v1/menu", headers=bistro_mgr_headers)
        assert warm_res.status_code == 200
        bistro_cache_key = menu_cache_key(ctx.bistro_id)
        assert bistro_cache_key in fake_redis.store

        stock_targets = [10, 12, 14, 16, 18, 20]
        barrier = asyncio.Barrier(len(stock_targets) + 4)

        async def _patch_bistro_stock(qty: int) -> int:
            await barrier.wait()
            resp = await client.patch(
                f"/api/v1/menu/{ctx.bistro_item_1_id}/stock",
                headers=bistro_mgr_headers,
                json={"stock_qty": qty, "reason": "Concurrent Day 08 stock update"},
            )
            return resp.status_code

        async def _cross_tenant_stock_attack() -> int:
            await barrier.wait()
            resp = await client.patch(
                f"/api/v1/menu/{ctx.bistro_item_1_id}/stock",
                headers=aegean_mgr_headers,
                json={"stock_qty": 0, "reason": "Unauthorized cross-tenant write"},
            )
            return resp.status_code

        async def _cross_tenant_table_attack() -> int:
            await barrier.wait()
            resp = await client.patch(
                f"/api/v1/tables/{ctx.bistro_table_id}",
                headers=aegean_mgr_headers,
                json={"status": "occupied"},
            )
            return resp.status_code

        results = await asyncio.gather(
            *[_patch_bistro_stock(qty) for qty in stock_targets],
            _cross_tenant_stock_attack(),
            _cross_tenant_stock_attack(),
            _cross_tenant_table_attack(),
            _cross_tenant_table_attack(),
        )
        assert results[:6] == [200] * 6
        assert results[6:] == [404] * 4
        assert bistro_cache_key not in fake_redis.store

        # Fresh read after cache invalidation must match the persisted DB value.
        refreshed_menu = await client.get("/api/v1/menu", headers=bistro_mgr_headers)
        assert refreshed_menu.status_code == 200
        refreshed_item = next(
            it for it in refreshed_menu.json()["items"] if it["id"] == str(ctx.bistro_item_1_id)
        )
        assert refreshed_item["stock_qty"] in stock_targets

        # Tenant B reads must never see Tenant A's items or tables.
        aegean_menu = await client.get("/api/v1/menu", headers=aegean_mgr_headers)
        assert aegean_menu.status_code == 200
        assert all(it["id"] != str(ctx.bistro_item_1_id) for it in aegean_menu.json()["items"])

        aegean_tables = await client.get("/api/v1/tables", headers=aegean_mgr_headers)
        assert aegean_tables.status_code == 200
        assert all(t["id"] != str(ctx.bistro_table_id) for t in aegean_tables.json()["items"])

    async with seeded_isolated_db.tenant_session(ctx.bistro_id) as verify_session:
        db_item = (
            await verify_session.execute(
                select(MenuItem).where(MenuItem.id == ctx.bistro_item_1_id)
            )
        ).scalar_one()
        assert db_item.stock_qty == refreshed_item["stock_qty"]

        ledger_rows = (
            await verify_session.execute(
                select(StockLedger).where(StockLedger.menu_item_id == ctx.bistro_item_1_id)
            )
        ).scalars().all()
        assert len(ledger_rows) == 6
        assert all(row.created_by_user_id == ctx.bistro_mgr_id for row in ledger_rows)

        audit_rows = (
            await verify_session.execute(
                select(AuditLog).where(
                    AuditLog.entity_id == ctx.bistro_item_1_id,
                    AuditLog.action == AuditAction.STOCK_UPDATED.value,
                )
            )
        ).scalars().all()
        assert len(audit_rows) == 6
        assert all(row.user_id == ctx.bistro_mgr_id for row in audit_rows)


@pytest.mark.asyncio
async def test_postgres_rls_atomic_stock_depletion_zero_overselling(
    seeded_isolated_db: IsolatedTestDB,
    fake_redis: InMemoryRedis,
) -> None:
    ctx = await _load_seeded_context(seeded_isolated_db)
    menu_settings_cls, create_menu_app = load_service_modules(
        "menu-stock-service",
        "MenuStockServiceSettings",
    )
    menu_settings = menu_settings_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    menu_app = create_menu_app(
        menu_settings,
        redis_client=fake_redis,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )
    bistro_mgr_headers = _auth_headers(
        user_id=ctx.bistro_mgr_id,
        tenant_id=ctx.bistro_id,
        role=UserRole.MANAGER,
        settings=menu_settings,
    )

    transport = ASGITransport(app=menu_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Scenario A: 20 same-tenant + 5 cross-tenant contenders for the last 1 unit.
        assert (
            await client.patch(
                f"/api/v1/menu/{ctx.bistro_item_1_id}/stock",
                headers=bistro_mgr_headers,
                json={"stock_qty": 1, "reason": "Last unit concurrency drill"},
            )
        ).status_code == 200

        barrier_a = asyncio.Barrier(25)

        async def _reserve_single(rls_tenant_id: UUID, param_tenant_id: UUID) -> int | None:
            await barrier_a.wait()
            async with seeded_isolated_db.tenant_session(rls_tenant_id) as session:
                res = await session.execute(
                    ATOMIC_STOCK_RESERVE_SQL,
                    {
                        "item_id": ctx.bistro_item_1_id,
                        "tenant_id": param_tenant_id,
                        "qty": 1,
                    },
                )
                row = res.first()
                return int(row.stock_qty) if row is not None else None

        tenant_a_tasks = [_reserve_single(ctx.bistro_id, ctx.bistro_id) for _ in range(20)]
        tenant_b_tasks = [
            _reserve_single(ctx.aegean_id, ctx.aegean_id),
            _reserve_single(ctx.aegean_id, ctx.aegean_id),
            _reserve_single(ctx.aegean_id, ctx.aegean_id),
            _reserve_single(ctx.aegean_id, ctx.bistro_id),
            _reserve_single(ctx.aegean_id, ctx.bistro_id),
        ]
        outcomes_a = await asyncio.gather(*(tenant_a_tasks + tenant_b_tasks))
        a_results = outcomes_a[:20]
        b_results = outcomes_a[20:]

        assert a_results.count(0) == 1
        assert a_results.count(None) == 19
        assert b_results == [None] * 5

        await fake_redis.delete(menu_cache_key(ctx.bistro_id))
        menu_after_a = await client.get("/api/v1/menu", headers=bistro_mgr_headers)
        assert menu_after_a.status_code == 200
        sold_out_entry = next(
            it for it in menu_after_a.json()["items"] if it["id"] == str(ctx.bistro_item_1_id)
        )
        assert sold_out_entry["stock_qty"] == 0
        assert sold_out_entry["is_sold_out"] is True

        # Scenario B: stock_qty = 5, 12 concurrent contenders requesting qty = 2.
        assert (
            await client.patch(
                f"/api/v1/menu/{ctx.bistro_item_1_id}/stock",
                headers=bistro_mgr_headers,
                json={"stock_qty": 5, "reason": "Batch depletion drill"},
            )
        ).status_code == 200

        barrier_b = asyncio.Barrier(12)

        async def _reserve_two() -> int | None:
            await barrier_b.wait()
            async with seeded_isolated_db.tenant_session(ctx.bistro_id) as session:
                res = await session.execute(
                    ATOMIC_STOCK_RESERVE_SQL,
                    {
                        "item_id": ctx.bistro_item_1_id,
                        "tenant_id": ctx.bistro_id,
                        "qty": 2,
                    },
                )
                row = res.first()
                return int(row.stock_qty) if row is not None else None

        outcomes_b = await asyncio.gather(*[_reserve_two() for _ in range(12)])
        winners_b = [qty for qty in outcomes_b if qty is not None]
        assert len(winners_b) == 2
        assert sorted(winners_b) == [1, 3]
        assert outcomes_b.count(None) == 10

        async with seeded_isolated_db.tenant_session(ctx.bistro_id) as verify_b:
            item_after_b = (
                await verify_b.execute(
                    select(MenuItem).where(MenuItem.id == ctx.bistro_item_1_id)
                )
            ).scalar_one()
            assert item_after_b.stock_qty == 1

        # Scenario C: Deadlock-free sorted 2-item reservation + full rollback on partial failure.
        for item_id in (ctx.bistro_item_1_id, ctx.bistro_item_2_id):
            assert (
                await client.patch(
                    f"/api/v1/menu/{item_id}/stock",
                    headers=bistro_mgr_headers,
                    json={"stock_qty": 3, "reason": "Multi-item deadlock-free drill"},
                )
            ).status_code == 200

        barrier_c = asyncio.Barrier(8)

        async def _reserve_pair(raw_pairs: list[tuple[UUID, int]]) -> bool:
            ordered = sort_reservation_items(raw_pairs)
            await barrier_c.wait()
            try:
                async with seeded_isolated_db.tenant_session(ctx.bistro_id) as session:
                    for target_item_id, qty in ordered:
                        res = await session.execute(
                            ATOMIC_STOCK_RESERVE_SQL,
                            {
                                "item_id": target_item_id,
                                "tenant_id": ctx.bistro_id,
                                "qty": qty,
                            },
                        )
                        if res.first() is None:
                            raise _InsufficientStockError()
                return True
            except _InsufficientStockError:
                return False

        forward_pair = [(ctx.bistro_item_1_id, 1), (ctx.bistro_item_2_id, 1)]
        reverse_pair = [(ctx.bistro_item_2_id, 1), (ctx.bistro_item_1_id, 1)]
        outcomes_c = await asyncio.gather(
            *[_reserve_pair(forward_pair) for _ in range(4)],
            *[_reserve_pair(reverse_pair) for _ in range(4)],
        )
        assert outcomes_c.count(True) == 3
        assert outcomes_c.count(False) == 5

        async with seeded_isolated_db.tenant_session(ctx.bistro_id) as verify_c:
            rows_c = (
                await verify_c.execute(
                    select(MenuItem).where(
                        MenuItem.id.in_([ctx.bistro_item_1_id, ctx.bistro_item_2_id])
                    )
                )
            ).scalars().all()
            assert len(rows_c) == 2
            assert all(row.stock_qty == 0 for row in rows_c)


@pytest.mark.asyncio
async def test_order_and_menu_services_concurrent_depletion_and_rls(
    seeded_isolated_db: IsolatedTestDB,
    fake_redis: InMemoryRedis,
) -> None:
    ctx = await _load_seeded_context(seeded_isolated_db)
    menu_settings_cls, create_menu_app = load_service_modules(
        "menu-stock-service",
        "MenuStockServiceSettings",
    )
    menu_settings = menu_settings_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    menu_app = create_menu_app(
        menu_settings,
        redis_client=fake_redis,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )

    order_settings_cls, create_order_app = load_service_modules(
        "order-service",
        "OrderServiceSettings",
    )
    order_settings = order_settings_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    order_app = create_order_app(
        order_settings,
        redis_client=fake_redis,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )

    if not has_post_orders_route(order_app):
        pytest.skip("order-service POST /api/v1/orders not yet merged onto dev.")

    bistro_mgr_headers = _auth_headers(
        user_id=ctx.bistro_mgr_id,
        tenant_id=ctx.bistro_id,
        role=UserRole.MANAGER,
        settings=menu_settings,
    )
    bistro_waiter_headers = _auth_headers(
        user_id=ctx.bistro_waiter_id,
        tenant_id=ctx.bistro_id,
        role=UserRole.WAITER,
        settings=order_settings,
    )
    aegean_waiter_headers = _auth_headers(
        user_id=ctx.aegean_waiter_id,
        tenant_id=ctx.aegean_id,
        role=UserRole.WAITER,
        settings=order_settings,
    )

    async with (
        AsyncClient(
            transport=ASGITransport(app=menu_app),
            base_url="http://menu-test",
        ) as menu_client,
        AsyncClient(
            transport=ASGITransport(app=order_app),
            base_url="http://order-test",
        ) as order_client,
    ):
        # 1. Cross-tenant RLS on POST /api/v1/orders must return 404.
        cross_table_res = await order_client.post(
            "/api/v1/orders",
            headers={**aegean_waiter_headers, "Idempotency-Key": str(uuid4())},
            json={
                "table_id": str(ctx.bistro_table_id),
                "items": [{"menu_item_id": str(ctx.aegean_item_id), "quantity": 1}],
            },
        )
        assert cross_table_res.status_code == 404

        cross_item_res = await order_client.post(
            "/api/v1/orders",
            headers={**aegean_waiter_headers, "Idempotency-Key": str(uuid4())},
            json={
                "table_id": str(ctx.aegean_table_id),
                "items": [{"menu_item_id": str(ctx.bistro_item_1_id), "quantity": 1}],
            },
        )
        assert cross_item_res.status_code == 404

        # 2. Probe whether Day 08 atomic stock deduction is active in order-service.
        assert (
            await menu_client.patch(
                f"/api/v1/menu/{ctx.bistro_item_1_id}/stock",
                headers=bistro_mgr_headers,
                json={"stock_qty": 1, "reason": "Probe Day 08 stock deduction"},
            )
        ).status_code == 200

        probe_res = await order_client.post(
            "/api/v1/orders",
            headers={**bistro_waiter_headers, "Idempotency-Key": str(uuid4())},
            json={
                "table_id": str(ctx.bistro_table_id),
                "items": [{"menu_item_id": str(ctx.bistro_item_1_id), "quantity": 1}],
            },
        )
        assert probe_res.status_code == 201

        async with seeded_isolated_db.tenant_session(ctx.bistro_id) as probe_session:
            probed_item = (
                await probe_session.execute(
                    select(MenuItem).where(MenuItem.id == ctx.bistro_item_1_id)
                )
            ).scalar_one()
            if probed_item.stock_qty == 1:
                pytest.skip("order-service Day 08 atomic stock deduction not yet merged onto dev.")

        # 3. Concurrent last-unit depletion via order-service (1 winner, 9 sold-out 400s).
        assert (
            await menu_client.patch(
                f"/api/v1/menu/{ctx.bistro_item_1_id}/stock",
                headers=bistro_mgr_headers,
                json={"stock_qty": 1, "reason": "Order concurrency test"},
            )
        ).status_code == 200

        race_barrier = asyncio.Barrier(10)

        async def _submit_race_order() -> tuple[int, dict[str, Any]]:
            await race_barrier.wait()
            resp = await order_client.post(
                "/api/v1/orders",
                headers={**bistro_waiter_headers, "Idempotency-Key": str(uuid4())},
                json={
                    "table_id": str(ctx.bistro_table_id),
                    "items": [{"menu_item_id": str(ctx.bistro_item_1_id), "quantity": 1}],
                },
            )
            return resp.status_code, resp.json()

        race_outcomes = await asyncio.gather(*[_submit_race_order() for _ in range(10)])
        created = [body for code, body in race_outcomes if code == 201]
        rejected = [body for code, body in race_outcomes if code == 400]
        assert len(created) == 1
        assert len(rejected) == 9
        for err_body in rejected:
            assert err_body["detail"] == "This item is currently sold out"
            assert err_body["menu_item_id"] == str(ctx.bistro_item_1_id)

        async with seeded_isolated_db.tenant_session(ctx.bistro_id) as after_race:
            item_after_race = (
                await after_race.execute(
                    select(MenuItem).where(MenuItem.id == ctx.bistro_item_1_id)
                )
            ).scalar_one()
            table_after_race = (
                await after_race.execute(
                    select(RestaurantTable).where(RestaurantTable.id == ctx.bistro_table_id)
                )
            ).scalar_one()
            assert item_after_race.stock_qty == 0
            assert table_after_race.status == "awaiting_order"

        # 4. Concurrent Idempotency-Key replay (NFR-8): 10 parallel retries -> 1 order, -1 stock.
        assert (
            await menu_client.patch(
                f"/api/v1/menu/{ctx.bistro_item_1_id}/stock",
                headers=bistro_mgr_headers,
                json={"stock_qty": 5, "reason": "Idempotency concurrency test"},
            )
        ).status_code == 200

        shared_key = str(uuid4())
        idem_barrier = asyncio.Barrier(10)

        async def _submit_duplicate_order() -> tuple[int, dict[str, Any]]:
            await idem_barrier.wait()
            resp = await order_client.post(
                "/api/v1/orders",
                headers={**bistro_waiter_headers, "Idempotency-Key": shared_key},
                json={
                    "table_id": str(ctx.bistro_table_id),
                    "items": [{"menu_item_id": str(ctx.bistro_item_1_id), "quantity": 1}],
                },
            )
            return resp.status_code, resp.json()

        idem_outcomes = await asyncio.gather(*[_submit_duplicate_order() for _ in range(10)])
        assert all(code == 201 for code, _ in idem_outcomes)
        returned_order_ids = {body["order_id"] for _, body in idem_outcomes}
        assert len(returned_order_ids) == 1
        winner_order_id = UUID(next(iter(returned_order_ids)))

        async with seeded_isolated_db.tenant_session(ctx.bistro_id) as after_idem:
            item_after_idem = (
                await after_idem.execute(
                    select(MenuItem).where(MenuItem.id == ctx.bistro_item_1_id)
                )
            ).scalar_one()
            matching_orders = (
                await after_idem.execute(
                    select(Order).where(Order.id == winner_order_id)
                )
            ).scalars().all()
            assert item_after_idem.stock_qty == 4
            assert len(matching_orders) == 1
