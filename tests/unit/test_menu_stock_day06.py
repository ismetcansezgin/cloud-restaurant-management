"""Unit tests for Day 06 menu-stock-service scaffold and Redis-cached Menu CRUD."""

from __future__ import annotations

import importlib
import json
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

from shared.models import MenuItem, Tenant, UserRole
from shared.security import create_access_token

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))


class _FakeScalarSequence:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)


class _FakeExecuteResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None

    def scalars(self) -> _FakeScalarSequence:
        return _FakeScalarSequence(self._rows)


class _InMemoryMenuSession:
    """AsyncSession double tracking DB menu queries and enforcing tenant_id RLS isolation."""

    def __init__(self, tenants: list[Tenant], items: list[MenuItem]) -> None:
        self._tenants = tenants
        self._items = items
        self._pending: list[Any] = []
        self.bound_tenant_id: str | None = None
        self.menu_query_count = 0

    def add(self, instance: Any) -> None:
        self._pending.append(instance)

    async def flush(self) -> None:
        for obj in self._pending:
            if isinstance(obj, MenuItem):
                if obj.id is None:
                    obj.id = uuid4()
                if obj not in self._items:
                    self._items.append(obj)
        self._pending.clear()

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
        sql = str(statement)
        if "set_config('app.tenant_id'" in sql and params is not None:
            self.bound_tenant_id = str(params["tenant_id"])
            return _FakeExecuteResult([])

        column_descriptions = getattr(statement, "column_descriptions", None)
        first_desc = column_descriptions[0] if column_descriptions else {}
        entity = first_desc.get("entity")
        expr = first_desc.get("expr")

        # Handle `select(Tenant.currency).where(Tenant.id == ...)`
        if entity is Tenant and getattr(expr, "name", None) == "currency":
            criteria = self._extract_criteria(statement)
            target_id = criteria.get("id")
            matched = [t.currency for t in self._tenants if t.id == target_id]
            return _FakeExecuteResult(matched)

        if entity is MenuItem:
            self.menu_query_count += 1
            return _FakeExecuteResult(self._match_items(statement))

        raise AssertionError(f"Unexpected statement in test double: {sql}")

    def _extract_criteria(self, statement: Any) -> dict[str, Any]:
        values: dict[str, Any] = {}
        for criterion in getattr(statement, "_where_criteria", ()):
            left = getattr(criterion, "left", None)
            right = getattr(criterion, "right", None)
            col_name = getattr(left, "name", None)
            if col_name is not None and hasattr(right, "value"):
                values[col_name] = right.value
        return values

    def _match_items(self, statement: Any) -> list[MenuItem]:
        if self.bound_tenant_id is None:
            return []
        criteria = self._extract_criteria(statement)
        matched = [
            item
            for item in self._items
            if str(item.tenant_id) == self.bound_tenant_id
            and ("id" not in criteria or item.id == criteria["id"])
            and ("tenant_id" not in criteria or item.tenant_id == criteria["tenant_id"])
        ]
        matched.sort(key=lambda it: (it.category, it.name))
        return matched

    async def __aenter__(self) -> _InMemoryMenuSession:
        self.bound_tenant_id = None
        self._pending = []
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if exc_type is not None:
            self._pending.clear()
        self.bound_tenant_id = None

    def begin(self) -> _InMemoryMenuSession:
        return self


class _FakeMenuRedis:
    """Async Redis double supporting menu cache get/set/delete and JTI checks."""

    def __init__(self, *, healthy: bool = True) -> None:
        self.healthy = healthy
        self.store: dict[str, str] = {}

    async def ping(self) -> bool:
        if not self.healthy:
            raise ConnectionError("Redis unavailable")
        return True

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> bool:
        self.store[key] = value
        return True

    async def delete(self, *keys: str) -> int:
        removed = 0
        for key in keys:
            if key in self.store:
                del self.store[key]
                removed += 1
        return removed

    async def exists(self, key: str) -> int:
        return 1 if key in self.store else 0

    async def aclose(self) -> None:
        return None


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


def test_menu_stock_service_health_and_readiness() -> None:
    config_mod, main_mod = _load_menu_modules()
    settings = config_mod.MenuStockServiceSettings(
        jwt_secret_key="unit-test-jwt-secret-key-32-bytes",
    )

    async def db_ok() -> bool:
        return True

    async def db_down() -> bool:
        return False

    healthy_app = main_mod.create_app(
        settings,
        redis_client=_FakeMenuRedis(healthy=True),
        db_checker=db_ok,
    )
    with TestClient(healthy_app) as client:
        assert client.get("/api/v1/menu/healthz").json() == {
            "status": "ok",
            "service": "menu-stock-service",
        }
        ready_res = client.get("/api/v1/menu/readyz")
        assert ready_res.status_code == 200
        assert ready_res.json()["checks"] == {"postgres": True, "redis": True}

    down_db_app = main_mod.create_app(
        settings,
        redis_client=_FakeMenuRedis(healthy=True),
        db_checker=db_down,
    )
    with TestClient(down_db_app) as client:
        assert client.get("/api/v1/menu/readyz").status_code == 503

    down_redis_app = main_mod.create_app(
        settings,
        redis_client=_FakeMenuRedis(healthy=False),
        db_checker=db_ok,
    )
    with TestClient(down_redis_app) as client:
        assert client.get("/api/v1/menu/readyz").status_code == 503


@pytest.mark.asyncio
async def test_menu_list_caching_filtering_and_tenant_isolation() -> None:
    config_mod, main_mod = _load_menu_modules()
    settings = config_mod.MenuStockServiceSettings(
        jwt_secret_key="unit-test-jwt-secret-key-32-bytes",
    )
    now = datetime.now(UTC)
    tenant_a = Tenant(id=uuid4(), slug="bistro", name="Bistro", currency="TRY", is_active=True)
    tenant_b = Tenant(id=uuid4(), slug="aegean", name="Aegean", currency="EUR", is_active=True)
    items = [
        MenuItem(
            id=uuid4(),
            tenant_id=tenant_a.id,
            name="Adana Kebap",
            category="Main Course",
            description="Spiced lamb kebab",
            price=Decimal("180.00"),
            stock_qty=12,
            is_available=True,
            created_at=now,
            updated_at=now,
        ),
        MenuItem(
            id=uuid4(),
            tenant_id=tenant_a.id,
            name="Lamb Shank",
            category="Main Course",
            description="Sold out special",
            price=Decimal("320.00"),
            stock_qty=0,
            is_available=True,
            created_at=now,
            updated_at=now,
        ),
        MenuItem(
            id=uuid4(),
            tenant_id=tenant_a.id,
            name="Ayran",
            category="Drink",
            description="Yogurt drink",
            price=Decimal("30.00"),
            stock_qty=20,
            is_available=True,
            created_at=now,
            updated_at=now,
        ),
        MenuItem(
            id=uuid4(),
            tenant_id=tenant_b.id,
            name="Secret Tenant B Dish",
            category="Main Course",
            description=None,
            price=Decimal("25.50"),
            stock_qty=5,
            is_available=True,
            created_at=now,
            updated_at=now,
        ),
    ]
    session = _InMemoryMenuSession([tenant_a, tenant_b], items)
    redis = _FakeMenuRedis()

    app = main_mod.create_app(
        settings,
        redis_client=redis,
        db_session_factory=lambda: session,
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/api/v1/menu")).status_code == 401

        waiter_token = create_access_token(
            user_id=uuid4(),
            tenant_id=tenant_a.id,
            role=UserRole.WAITER,
            settings=settings,
        )
        chef_token = create_access_token(
            user_id=uuid4(),
            tenant_id=tenant_a.id,
            role=UserRole.CHEF,
            settings=settings,
        )

        # Cache miss -> queries DB once and populates `tenant:{tenant_a.id}:menu`.
        first_res = await client.get(
            "/api/v1/menu",
            headers={"Authorization": f"Bearer {waiter_token}"},
        )
        assert first_res.status_code == 200
        assert session.menu_query_count == 1
        first_items = first_res.json()["items"]
        assert len(first_items) == 3
        assert all(it["name"] != "Secret Tenant B Dish" for it in first_items)

        sold_out_item = next(it for it in first_items if it["name"] == "Lamb Shank")
        assert sold_out_item["is_sold_out"] is True
        assert sold_out_item["price"] == "320.00"
        assert sold_out_item["currency"] == "TRY"

        cache_key = f"tenant:{tenant_a.id}:menu"
        assert cache_key in redis.store
        assert len(json.loads(redis.store[cache_key])) == 3

        # Second call with filters hits Redis cache without querying DB again.
        filtered_res = await client.get(
            "/api/v1/menu?category=main%20course&available_only=true",
            headers={"Authorization": f"Bearer {chef_token}"},
        )
        assert filtered_res.status_code == 200
        assert session.menu_query_count == 1
        filtered_items = filtered_res.json()["items"]
        assert [it["name"] for it in filtered_items] == ["Adana Kebap"]


@pytest.mark.asyncio
async def test_menu_create_update_rbac_validation_and_cache_invalidation() -> None:
    config_mod, main_mod = _load_menu_modules()
    settings = config_mod.MenuStockServiceSettings(
        jwt_secret_key="unit-test-jwt-secret-key-32-bytes",
    )
    now = datetime.now(UTC)
    tenant_a = Tenant(id=uuid4(), slug="bistro", name="Bistro", currency="TRY", is_active=True)
    tenant_b = Tenant(id=uuid4(), slug="aegean", name="Aegean", currency="TRY", is_active=True)
    tenant_b_item = MenuItem(
        id=uuid4(),
        tenant_id=tenant_b.id,
        name="Tenant B Pasta",
        category="Main Course",
        description=None,
        price=Decimal("150.00"),
        stock_qty=5,
        is_available=True,
        created_at=now,
        updated_at=now,
    )
    session = _InMemoryMenuSession([tenant_a, tenant_b], [tenant_b_item])
    redis = _FakeMenuRedis()

    app = main_mod.create_app(
        settings,
        redis_client=redis,
        db_session_factory=lambda: session,
    )

    manager_token = create_access_token(
        user_id=uuid4(),
        tenant_id=tenant_a.id,
        role=UserRole.MANAGER,
        settings=settings,
    )
    mgr_headers = {"Authorization": f"Bearer {manager_token}"}

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        for role in (UserRole.WAITER, UserRole.CHEF, UserRole.CASHIER):
            token = create_access_token(
                user_id=uuid4(),
                tenant_id=tenant_a.id,
                role=role,
                settings=settings,
            )
            assert (
                await client.post(
                    "/api/v1/menu",
                    headers={"Authorization": f"Bearer {token}"},
                    json={"name": "Soup", "category": "Soup", "price": "50.00", "stock_qty": 10},
                )
            ).status_code == 403

        # Seed cache first, then create -> cache invalidated.
        await client.get("/api/v1/menu", headers=mgr_headers)
        cache_key = f"tenant:{tenant_a.id}:menu"
        assert cache_key in redis.store

        create_res = await client.post(
            "/api/v1/menu",
            headers=mgr_headers,
            json={
                "name": "Mercimek Corbasi",
                "category": "Soup",
                "description": "Red lentil soup",
                "price": "85.00",
                "stock_qty": 40,
                "is_available": True,
            },
        )
        assert create_res.status_code == 201
        created = create_res.json()
        assert created["price"] == "85.00"
        assert created["currency"] == "TRY"
        assert created["is_sold_out"] is False
        assert cache_key not in redis.store
        item_id = UUID(created["id"])

        # Invalid price / stock_qty -> 422.
        assert (
            await client.post(
                "/api/v1/menu",
                headers=mgr_headers,
                json={"name": "Bad", "category": "Soup", "price": "0.00", "stock_qty": 5},
            )
        ).status_code == 422
        assert (
            await client.post(
                "/api/v1/menu",
                headers=mgr_headers,
                json={"name": "Bad", "category": "Soup", "price": "10.00", "stock_qty": -1},
            )
        ).status_code == 422

        # Re-warm cache, then PATCH -> updates item and invalidates cache.
        await client.get("/api/v1/menu", headers=mgr_headers)
        assert cache_key in redis.store

        patch_res = await client.patch(
            f"/api/v1/menu/{item_id}",
            headers=mgr_headers,
            json={"name": "Mercimek Corbasi (Special)", "price": "195.00", "is_available": False},
        )
        assert patch_res.status_code == 200
        patched = patch_res.json()
        assert patched["name"] == "Mercimek Corbasi (Special)"
        assert patched["price"] == "195.00"
        assert patched["is_available"] is False
        assert patched["is_sold_out"] is True
        assert cache_key not in redis.store

        # Cross-tenant PATCH -> 404 Not Found.
        cross_patch = await client.patch(
            f"/api/v1/menu/{tenant_b_item.id}",
            headers=mgr_headers,
            json={"price": "99.00"},
        )
        assert cross_patch.status_code == 404
