"""Unit tests for deterministic database seeding and auth-service FastAPI scaffold."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from shared.models import MenuItem, RestaurantTable, Tenant, User, UserRole
from shared.security import verify_password

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from scripts.seed import (  # noqa: E402
    DEFAULT_DEMO_PASSWORD,
    build_seed_plan,
    seed_database,
)


class _InMemorySeedSession:
    """Minimal async session double simulating `get`, `add`, and `flush`."""

    def __init__(self) -> None:
        self.store: dict[tuple[type[Any], UUID], Any] = {}
        self.pending: list[Any] = []

    async def get(self, model: type[Any], ident: UUID) -> Any:
        return self.store.get((model, ident))

    def add(self, instance: Any) -> None:
        self.pending.append(instance)

    async def flush(self) -> None:
        # Flush children first to catch missing parent-first flushes (matches SQLAlchemy UoW).
        children = [obj for obj in self.pending if not isinstance(obj, Tenant)]
        parents = [obj for obj in self.pending if isinstance(obj, Tenant)]
        for obj in children:
            tenant_id = getattr(obj, "tenant_id", None)
            assert tenant_id is not None and (Tenant, tenant_id) in self.store, (
                f"FK violation: parent Tenant {tenant_id} must flush before "
                f"{type(obj).__name__}"
            )
            self.store[(type(obj), obj.id)] = obj
        for obj in parents:
            self.store[(type(obj), obj.id)] = obj
        self.pending.clear()


class _StubRedis:
    def __init__(self, *, healthy: bool = True) -> None:
        self.healthy = healthy

    async def ping(self) -> bool:
        if not self.healthy:
            raise ConnectionError("Redis unavailable")
        return True

    async def aclose(self) -> None:
        return None


def _load_auth_modules() -> tuple[ModuleType, ModuleType]:
    service_path = ROOT_DIR / "services" / "auth-service"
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


def test_build_seed_plan_is_deterministic_and_matches_day04_counts() -> None:
    plan_first = build_seed_plan()
    plan_second = build_seed_plan()
    assert plan_first == plan_second
    assert len(plan_first) == 2

    expected_roles = {UserRole.WAITER, UserRole.CHEF, UserRole.CASHIER, UserRole.MANAGER}
    for tenant in plan_first:
        assert len(tenant.users) == 4
        assert {u.role for u in tenant.users} == expected_roles

        assert len(tenant.tables) == 12
        assert [t.table_number for t in tenant.tables] == list(range(1, 13))

        assert len(tenant.menu_items) == 15
        sold_out = [item for item in tenant.menu_items if item.stock_qty == 0]
        assert len(sold_out) >= 1
        assert all(item.price > 0 for item in tenant.menu_items)


@pytest.mark.asyncio
async def test_seed_database_is_idempotent_and_hashes_with_argon2id() -> None:
    session = _InMemorySeedSession()

    first_summary = await seed_database(session)  # type: ignore[arg-type]
    assert first_summary.tenants_created == 2
    assert first_summary.tenants_existing == 0
    assert first_summary.users_created == 8
    assert first_summary.tables_created == 24
    assert first_summary.menu_items_created == 30

    stored_users = [obj for (model, _), obj in session.store.items() if model is User]
    assert len(stored_users) == 8
    assert all(u.password_hash.startswith("$argon2id$") for u in stored_users)
    assert verify_password(DEFAULT_DEMO_PASSWORD, stored_users[0].password_hash) is True

    stored_tenants = [obj for (model, _), obj in session.store.items() if model is Tenant]
    stored_tables = [obj for (model, _), obj in session.store.items() if model is RestaurantTable]
    stored_items = [obj for (model, _), obj in session.store.items() if model is MenuItem]
    assert len(stored_tenants) == 2
    assert len(stored_tables) == 24
    assert len(stored_items) == 30
    assert all(tbl.status == "empty" and tbl.qr_version == 1 for tbl in stored_tables)

    second_summary = await seed_database(session)  # type: ignore[arg-type]
    assert second_summary.tenants_created == 0
    assert second_summary.tenants_existing == 2
    assert second_summary.users_created == 0
    assert second_summary.users_existing == 8
    assert second_summary.tables_created == 0
    assert second_summary.tables_existing == 24
    assert second_summary.menu_items_created == 0
    assert second_summary.menu_items_existing == 30
    assert len(session.store) == 2 + 8 + 24 + 30


def test_auth_service_health_and_readiness() -> None:
    config_mod, main_mod = _load_auth_modules()
    settings = config_mod.AuthServiceSettings(
        jwt_secret_key="unit-test-jwt-secret-key-32-bytes",
    )

    async def db_ok() -> bool:
        return True

    async def db_down() -> bool:
        return False

    healthy_app = main_mod.create_app(
        settings,
        redis_client=_StubRedis(healthy=True),
        db_checker=db_ok,
    )
    with TestClient(healthy_app) as client:
        res_health = client.get("/api/v1/auth/healthz")
        assert res_health.status_code == 200
        assert res_health.json() == {"status": "ok", "service": "auth-service"}

        res_ready = client.get("/api/v1/auth/readyz")
        assert res_ready.status_code == 200
        assert res_ready.json() == {
            "status": "ok",
            "service": "auth-service",
            "checks": {"postgres": True, "redis": True},
        }

    unhealthy_db = main_mod.create_app(
        settings,
        redis_client=_StubRedis(healthy=True),
        db_checker=db_down,
    )
    with TestClient(unhealthy_db) as client:
        res = client.get("/api/v1/auth/readyz")
        assert res.status_code == 503
        assert res.json()["checks"] == {"postgres": False, "redis": True}

    unhealthy_redis = main_mod.create_app(
        settings,
        redis_client=_StubRedis(healthy=False),
        db_checker=db_ok,
    )
    with TestClient(unhealthy_redis) as client:
        res = client.get("/api/v1/auth/readyz")
        assert res.status_code == 503
        assert res.json()["checks"] == {"postgres": True, "redis": False}
