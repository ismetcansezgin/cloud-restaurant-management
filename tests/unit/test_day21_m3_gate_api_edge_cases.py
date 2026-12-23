"""Day 21 Milestone 3 Gate unit tests for API edge-case fixes in owned services.

Covers `@Nizco07` Day 21 deliverables (`docs/IMPLEMENTATION_PLAN.md`):
- `PATCH /api/v1/menu/{id}` rejects explicit `null` for non-nullable columns (`name`, `category`,
  `price`, `is_available`) with `422`, while allowing `{"description": null}` to clear notes.
- `GET /api/v1/tables/{id}/qr-token`, `POST /api/v1/tables/{id}/qr-token/rotate`,
  `GET /api/v1/auth/me`, and `GET /api/v1/auth/users` all return `Cache-Control: no-store`.
- `POST /api/v1/auth/login` scopes rate limiting by Nginx-forwarded client IP (`X-Real-IP` /
  `X-Forwarded-For`) so a locked-out device never blocks a second tablet sharing the tenant.
- `POST /api/v1/auth/users` translates concurrent unique-email `IntegrityError` into `409`.
- `GET /api/v1/audit-logs` invalid date errors use `HTTP_422_UNPROCESSABLE_CONTENT` without
  Starlette deprecation warnings.
- Multi-service offline dry run across `auth-service`, `menu-stock-service`, and `order-service`:
  login -> `/me` (`no-store`) -> QR issue (`no-store`) -> QR menu `200` -> QR rotate (`no-store`)
  -> old QR `401`, new QR `200` -> logout revokes access JTI (`401` on `/auth/me`).
"""

from __future__ import annotations

import importlib
import sys
import warnings
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import IntegrityError
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis
from tests.unit.test_audit_logs_day10 import _InMemoryAuditSession
from tests.unit.test_auth_day06 import _InMemoryAuthSession
from tests.unit.test_menu_stock_day07 import _InMemoryMenuTableSession
from tests.unit.test_order_day11_qr import _InMemoryQrSession

from shared.models import MenuItem, RestaurantTable, TableStatus, Tenant, User, UserRole
from shared.redis_client import menu_cache_key
from shared.security import create_access_token, hash_password

ROOT_DIR = Path(__file__).resolve().parents[2]


def _load_service(service_dir: str, settings_attr: str) -> tuple[ModuleType, ModuleType, type[Any]]:
    service_path = ROOT_DIR / "services" / service_dir
    for name in [k for k in sys.modules if k == "app" or k.startswith("app.")]:
        sys.modules.pop(name, None)
    sys.path.insert(0, str(service_path))
    try:
        config_mod = importlib.import_module("app.config")
        main_mod = importlib.import_module("app.main")
        settings_cls = getattr(config_mod, settings_attr)
        return config_mod, main_mod, settings_cls
    finally:
        if sys.path and sys.path[0] == str(service_path):
            sys.path.pop(0)


class _DuplicateEmailFlushSession(_InMemoryAuthSession):
    """Auth session double simulating a concurrent unique-email IntegrityError on flush()."""

    async def flush(self) -> None:
        if any(isinstance(obj, User) for obj in self._pending):
            raise IntegrityError("duplicate email", {}, Exception("uq_users_tenant_email"))
        await super().flush()


def _make_tenant_and_users() -> tuple[Tenant, User, User]:
    now = datetime.now(UTC)
    tenant = Tenant(
        id=uuid4(),
        slug="bistro-istanbul",
        name="Bistro Istanbul",
        currency="TRY",
        is_active=True,
    )
    pw_hash = hash_password("StrongPass123!")
    manager = User(
        id=uuid4(),
        tenant_id=tenant.id,
        full_name="Deniz Manager",
        email="manager@bistro.local",
        password_hash=pw_hash,
        role=UserRole.MANAGER.value,
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    waiter = User(
        id=uuid4(),
        tenant_id=tenant.id,
        full_name="Ali Waiter",
        email="waiter@bistro.local",
        password_hash=pw_hash,
        role=UserRole.WAITER.value,
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    return tenant, manager, waiter


@pytest.mark.asyncio
async def test_menu_patch_rejects_explicit_null_non_nullable_fields_and_allows_clearing_description(
) -> None:
    """Explicit nulls on NOT NULL columns return 422; description=null clears cleanly."""
    now = datetime.now(UTC)
    tenant, manager, _ = _make_tenant_and_users()
    item = MenuItem(
        id=uuid4(),
        tenant_id=tenant.id,
        name="Adana Kebap",
        category="Main Course",
        description="Charcoal lamb kebab",
        price=Decimal("180.00"),
        stock_qty=10,
        is_available=True,
        created_at=now,
        updated_at=now,
    )
    redis = InMemoryRedis()
    session = _InMemoryMenuTableSession([tenant], [item], [])
    _, menu_main, menu_settings_cls = _load_service(
        "menu-stock-service", "MenuStockServiceSettings"
    )
    settings = menu_settings_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    app = menu_main.create_app(settings, redis_client=redis, db_session_factory=lambda: session)
    mgr_tok = create_access_token(
        user_id=manager.id, tenant_id=tenant.id, role=UserRole.MANAGER, settings=settings
    )
    mgr_hdrs = {"Authorization": f"Bearer {mgr_tok}"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://menu") as client:
        warm = await client.get("/api/v1/menu", headers=mgr_hdrs)
        assert warm.status_code == 200
        assert menu_cache_key(tenant.id) in redis.store

        for field_name in ("name", "category", "price", "is_available"):
            res = await client.patch(
                f"/api/v1/menu/{item.id}",
                headers=mgr_hdrs,
                json={field_name: None},
            )
            assert res.status_code == 422, f"{field_name}=null should return 422, got {res.text}"
            assert field_name in res.text

        assert menu_cache_key(tenant.id) in redis.store
        assert item.name == "Adana Kebap"
        assert item.category == "Main Course"
        assert item.price == Decimal("180.00")
        assert item.is_available is True

        clear_desc = await client.patch(
            f"/api/v1/menu/{item.id}",
            headers=mgr_hdrs,
            json={"description": None},
        )
        assert clear_desc.status_code == 200
        assert clear_desc.json()["description"] is None
        assert item.description is None
        assert menu_cache_key(tenant.id) not in redis.store


@pytest.mark.asyncio
async def test_qr_token_and_auth_profile_endpoints_return_no_store_headers() -> None:
    """Credential-bearing QR token and auth profile/list endpoints emit Cache-Control: no-store."""
    now = datetime.now(UTC)
    tenant, manager, waiter = _make_tenant_and_users()
    table = RestaurantTable(
        id=uuid4(),
        tenant_id=tenant.id,
        table_number=1,
        name="Table 1",
        capacity=4,
        status=TableStatus.EMPTY.value,
        qr_version=1,
        created_at=now,
        updated_at=now,
    )
    redis = InMemoryRedis()

    _, menu_main, menu_settings_cls = _load_service(
        "menu-stock-service", "MenuStockServiceSettings"
    )
    menu_settings = menu_settings_cls(
        jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET
    )
    menu_session = _InMemoryMenuTableSession([tenant], [], [table])
    menu_app = menu_main.create_app(
        menu_settings, redis_client=redis, db_session_factory=lambda: menu_session
    )

    _, auth_main, auth_settings_cls = _load_service("auth-service", "AuthServiceSettings")
    auth_settings = auth_settings_cls(
        jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET
    )
    auth_session = _InMemoryAuthSession([tenant], [manager, waiter])
    auth_app = auth_main.create_app(
        auth_settings, redis_client=redis, db_session_factory=lambda: auth_session
    )

    mgr_tok = create_access_token(
        user_id=manager.id, tenant_id=tenant.id, role=UserRole.MANAGER, settings=menu_settings
    )
    hdrs = {"Authorization": f"Bearer {mgr_tok}"}

    async with (
        AsyncClient(transport=ASGITransport(app=menu_app), base_url="http://menu") as menu_cli,
        AsyncClient(transport=ASGITransport(app=auth_app), base_url="http://auth") as auth_cli,
    ):
        qr_get = await menu_cli.get(f"/api/v1/tables/{table.id}/qr-token", headers=hdrs)
        assert qr_get.status_code == 200
        assert qr_get.headers.get("cache-control") == "no-store"

        qr_rot = await menu_cli.post(f"/api/v1/tables/{table.id}/qr-token/rotate", headers=hdrs)
        assert qr_rot.status_code == 200
        assert qr_rot.headers.get("cache-control") == "no-store"

        me_res = await auth_cli.get("/api/v1/auth/me", headers=hdrs)
        assert me_res.status_code == 200
        assert me_res.headers.get("cache-control") == "no-store"

        users_res = await auth_cli.get("/api/v1/auth/users", headers=hdrs)
        assert users_res.status_code == 200
        assert users_res.headers.get("cache-control") == "no-store"


@pytest.mark.asyncio
async def test_login_rate_limit_isolates_proxied_client_ips_and_staff_create_handles_integrity_race(
) -> None:
    """Nginx-forwarded client IPs isolate login throttles; flush IntegrityError returns 409."""
    tenant, manager, waiter = _make_tenant_and_users()
    redis = InMemoryRedis()
    auth_session = _InMemoryAuthSession([tenant], [manager, waiter])

    _, auth_main, auth_settings_cls = _load_service("auth-service", "AuthServiceSettings")
    settings = auth_settings_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
        login_rate_limit_max_attempts=2,
        login_rate_limit_window_seconds=60,
    )
    app = auth_main.create_app(
        settings, redis_client=redis, db_session_factory=lambda: auth_session
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://auth") as client:
        for _ in range(2):
            fail = await client.post(
                "/api/v1/auth/login",
                headers={"X-Real-IP": "192.168.1.50"},
                json={
                    "tenant_slug": "bistro-istanbul",
                    "email": "waiter@bistro.local",
                    "password": "WrongPassword!",
                },
            )
            assert fail.status_code == 401

        locked = await client.post(
            "/api/v1/auth/login",
            headers={"X-Real-IP": "192.168.1.50"},
            json={
                "tenant_slug": "bistro-istanbul",
                "email": "waiter@bistro.local",
                "password": "StrongPass123!",
            },
        )
        assert locked.status_code == 429

        other_device = await client.post(
            "/api/v1/auth/login",
            headers={"X-Real-IP": "192.168.1.51"},
            json={
                "tenant_slug": "bistro-istanbul",
                "email": "waiter@bistro.local",
                "password": "StrongPass123!",
            },
        )
        assert other_device.status_code == 200

    # Concurrent IntegrityError on POST /api/v1/auth/users returns 409 instead of 500
    race_session = _DuplicateEmailFlushSession([tenant], [manager])
    race_app = auth_main.create_app(
        settings, redis_client=redis, db_session_factory=lambda: race_session
    )
    mgr_tok = create_access_token(
        user_id=manager.id, tenant_id=tenant.id, role=UserRole.MANAGER, settings=settings
    )
    async with AsyncClient(
        transport=ASGITransport(app=race_app), base_url="http://auth"
    ) as race_cli:
        conflict = await race_cli.post(
            "/api/v1/auth/users",
            headers={"Authorization": f"Bearer {mgr_tok}"},
            json={
                "full_name": "Race User",
                "email": "race@bistro.local",
                "role": "waiter",
                "password": "TempPassword123!",
            },
        )
        assert conflict.status_code == 409
        assert "already exists" in conflict.json()["detail"].lower()


@pytest.mark.asyncio
async def test_audit_logs_invalid_dates_return_422_without_deprecation_warnings() -> None:
    """Invalid date bounds on GET /api/v1/audit-logs return 422 with zero deprecation warnings."""
    tenant, manager, _ = _make_tenant_and_users()
    redis = InMemoryRedis()
    audit_session = _InMemoryAuditSession([])
    _, menu_main, menu_settings_cls = _load_service(
        "menu-stock-service", "MenuStockServiceSettings"
    )
    settings = menu_settings_cls(
        jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET
    )
    app = menu_main.create_app(
        settings, redis_client=redis, db_session_factory=lambda: audit_session
    )
    mgr_tok = create_access_token(
        user_id=manager.id, tenant_id=tenant.id, role=UserRole.MANAGER, settings=settings
    )
    hdrs = {"Authorization": f"Bearer {mgr_tok}"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://menu") as client:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            bad_from = await client.get("/api/v1/audit-logs?from=not-a-date", headers=hdrs)
            bad_to = await client.get("/api/v1/audit-logs?to=   ", headers=hdrs)
            inverted = await client.get(
                "/api/v1/audit-logs?from=2026-12-23&to=2026-12-20", headers=hdrs
            )

    assert bad_from.status_code == 422
    assert bad_to.status_code == 422
    assert inverted.status_code == 422
    deprecated_422 = [
        w for w in caught if "HTTP_422_UNPROCESSABLE_ENTITY" in str(w.message)
    ]
    assert deprecated_422 == []


@pytest.mark.asyncio
async def test_m3_gate_offline_auth_qr_rotation_and_menu_propagation_walkthrough() -> None:
    """Offline dry run: login -> /me -> QR issue -> QR menu -> rotate -> old 401 -> logout 401."""
    now = datetime.now(UTC)
    tenant, manager, waiter = _make_tenant_and_users()
    table = RestaurantTable(
        id=uuid4(),
        tenant_id=tenant.id,
        table_number=3,
        name="Table 3",
        capacity=4,
        status=TableStatus.EMPTY.value,
        qr_version=1,
        created_at=now,
        updated_at=now,
    )
    item = MenuItem(
        id=uuid4(),
        tenant_id=tenant.id,
        name="Mercimek Corbasi",
        category="Soup",
        description="Red lentil soup",
        price=Decimal("85.00"),
        stock_qty=12,
        is_available=True,
        created_at=now,
        updated_at=now,
    )
    redis = InMemoryRedis()
    tenants = [tenant]
    tables = [table]
    items = [item]

    auth_session = _InMemoryAuthSession(tenants, [manager, waiter])
    menu_session = _InMemoryMenuTableSession(tenants, items, tables)
    qr_session = _InMemoryQrSession(tenants, tables, items)

    _, auth_main, auth_settings_cls = _load_service("auth-service", "AuthServiceSettings")
    auth_app = auth_main.create_app(
        auth_settings_cls(jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET),
        redis_client=redis,
        db_session_factory=lambda: auth_session,
    )

    _, menu_main, menu_settings_cls = _load_service(
        "menu-stock-service", "MenuStockServiceSettings"
    )
    menu_app = menu_main.create_app(
        menu_settings_cls(jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET),
        redis_client=redis,
        db_session_factory=lambda: menu_session,
    )

    _, order_main, order_settings_cls = _load_service("order-service", "OrderServiceSettings")
    order_app = order_main.create_app(
        order_settings_cls(jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET),
        redis_client=redis,
        db_session_factory=lambda: qr_session,
    )

    async with (
        AsyncClient(transport=ASGITransport(app=auth_app), base_url="http://auth") as auth_cli,
        AsyncClient(transport=ASGITransport(app=menu_app), base_url="http://menu") as menu_cli,
        AsyncClient(transport=ASGITransport(app=order_app), base_url="http://order") as order_cli,
    ):
        login_res = await auth_cli.post(
            "/api/v1/auth/login",
            json={
                "tenant_slug": "bistro-istanbul",
                "email": "manager@bistro.local",
                "password": "StrongPass123!",
            },
        )
        assert login_res.status_code == 200
        tokens = login_res.json()
        mgr_hdrs = {"Authorization": f"Bearer {tokens['access_token']}"}

        me_res = await auth_cli.get("/api/v1/auth/me", headers=mgr_hdrs)
        assert me_res.status_code == 200
        assert me_res.headers.get("cache-control") == "no-store"

        qr_issue = await menu_cli.get(f"/api/v1/tables/{table.id}/qr-token", headers=mgr_hdrs)
        assert qr_issue.status_code == 200
        assert qr_issue.headers.get("cache-control") == "no-store"
        old_qr = qr_issue.json()["qr_token"]

        assert (await order_cli.get(f"/api/v1/qr/{old_qr}/menu")).status_code == 200

        qr_rotate = await menu_cli.post(
            f"/api/v1/tables/{table.id}/qr-token/rotate", headers=mgr_hdrs
        )
        assert qr_rotate.status_code == 200
        assert qr_rotate.headers.get("cache-control") == "no-store"
        new_qr = qr_rotate.json()["qr_token"]

        assert (await order_cli.get(f"/api/v1/qr/{old_qr}/menu")).status_code == 401
        assert (await order_cli.get(f"/api/v1/qr/{new_qr}/menu")).status_code == 200

        logout_res = await auth_cli.post(
            "/api/v1/auth/logout",
            headers=mgr_hdrs,
            json={"refresh_token": tokens["refresh_token"]},
        )
        assert logout_res.status_code == 204
        assert (await auth_cli.get("/api/v1/auth/me", headers=mgr_hdrs)).status_code == 401
