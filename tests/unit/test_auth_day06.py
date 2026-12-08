"""Unit tests for Day 06 auth-service features: /refresh, rate limiting, and /users CRUD."""

from __future__ import annotations

import importlib
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from shared.models import Tenant, User, UserRole
from shared.security import (
    create_access_token,
    create_refresh_token,
    decode_jwt_token,
    hash_password,
    verify_password,
)

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from scripts.seed import DEFAULT_DEMO_PASSWORD, build_seed_plan  # noqa: E402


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


class _InMemoryAuthSession:
    """AsyncSession double simulating PostgreSQL RLS, user persistence, and audit logs."""

    def __init__(self, tenants: list[Tenant], users: list[User]) -> None:
        self._tenants = tenants
        self._users = users
        self._pending: list[Any] = []
        self.bound_tenant_id: str | None = None
        self._tx_audit_logs: list[dict[str, Any]] = []
        self.committed_audit_logs: list[dict[str, Any]] = []

    def add(self, instance: Any) -> None:
        self._pending.append(instance)

    async def flush(self) -> None:
        for obj in self._pending:
            if isinstance(obj, User):
                if obj.id is None:
                    obj.id = uuid4()
                if obj not in self._users:
                    self._users.append(obj)
        self._pending.clear()

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
        sql = str(statement)
        if "set_config('app.tenant_id'" in sql and params is not None:
            self.bound_tenant_id = str(params["tenant_id"])
            return _FakeExecuteResult([])

        if "INSERT INTO audit_logs" in sql and params is not None:
            self._tx_audit_logs.append(
                {
                    "id": params["id"],
                    "tenant_id": params["tenant_id"],
                    "user_id": params["user_id"],
                    "action": params["action"],
                    "entity_type": params["entity_type"],
                    "entity_id": params["entity_id"],
                    "metadata": json.loads(params["metadata"]),
                }
            )
            return _FakeExecuteResult([])

        column_descriptions = getattr(statement, "column_descriptions", None)
        entity = column_descriptions[0]["entity"] if column_descriptions else None

        if entity is Tenant:
            return _FakeExecuteResult(self._match_tenants(statement))

        if entity is User:
            return _FakeExecuteResult(self._match_users(statement))

        raise AssertionError(f"Unexpected statement in test double: {sql}")

    def _extract_criteria(self, statement: Any) -> dict[str, Any]:
        values: dict[str, Any] = {}
        for criterion in getattr(statement, "_where_criteria", ()):
            left = getattr(criterion, "left", None)
            right = getattr(criterion, "right", None)
            col_name = getattr(left, "name", None)
            if col_name is None:
                continue
            if hasattr(right, "value"):
                values[col_name] = right.value
            else:
                values[col_name] = True
        return values

    def _match_tenants(self, statement: Any) -> list[Tenant]:
        criteria = self._extract_criteria(statement)
        matched: list[Tenant] = []
        for tenant in self._tenants:
            if "slug" in criteria and tenant.slug != criteria["slug"]:
                continue
            if "id" in criteria and tenant.id != criteria["id"]:
                continue
            if criteria.get("is_active") is True and not tenant.is_active:
                continue
            matched.append(tenant)
        return matched

    def _match_users(self, statement: Any) -> list[User]:
        if self.bound_tenant_id is None:
            return []
        criteria = self._extract_criteria(statement)
        matched: list[User] = []
        for user in self._users:
            if str(user.tenant_id) != self.bound_tenant_id:
                continue
            if "tenant_id" in criteria and user.tenant_id != criteria["tenant_id"]:
                continue
            if "email" in criteria and user.email != criteria["email"]:
                continue
            if "id" in criteria and user.id != criteria["id"]:
                continue
            if criteria.get("is_active") is True and not user.is_active:
                continue
            matched.append(user)
        return matched

    async def __aenter__(self) -> _InMemoryAuthSession:
        self.bound_tenant_id = None
        self._tx_audit_logs = []
        self._pending = []
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if exc_type is None:
            self.committed_audit_logs.extend(self._tx_audit_logs)
        else:
            self._pending.clear()
        self._tx_audit_logs = []
        self.bound_tenant_id = None

    def begin(self) -> _InMemoryAuthSession:
        return self


class _RateLimitRedis:
    """In-memory Redis double supporting JTI revocation and failed-login counters."""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.ttls: dict[str, int] = {}

    async def ping(self) -> bool:
        return True

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> bool:
        self.store[key] = value
        if ex is not None:
            self.ttls[key] = ex
        return True

    async def incr(self, key: str) -> int:
        next_val = int(self.store.get(key, "0")) + 1
        self.store[key] = str(next_val)
        return next_val

    async def expire(self, key: str, seconds: int) -> bool:
        self.ttls[key] = seconds
        return True

    async def delete(self, *keys: str) -> int:
        deleted = 0
        for key in keys:
            if key in self.store:
                del self.store[key]
                deleted += 1
        return deleted

    async def exists(self, key: str) -> int:
        return 1 if key in self.store else 0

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


def _build_seeded_store() -> tuple[list[Tenant], list[User]]:
    pw_hash = hash_password(DEFAULT_DEMO_PASSWORD)
    tenants: list[Tenant] = []
    users: list[User] = []
    now = datetime.now(UTC)
    for t_spec in build_seed_plan():
        tenants.append(
            Tenant(
                id=t_spec.id,
                slug=t_spec.slug,
                name=t_spec.name,
                currency=t_spec.currency,
                tax_rate=t_spec.tax_rate,
                is_active=True,
                created_at=now,
                updated_at=now,
            )
        )
        for u_spec in t_spec.users:
            users.append(
                User(
                    id=u_spec.id,
                    tenant_id=t_spec.id,
                    full_name=u_spec.full_name,
                    email=u_spec.email,
                    password_hash=pw_hash,
                    role=u_spec.role.value,
                    is_active=True,
                    created_at=now,
                    updated_at=now,
                )
            )
    return tenants, users


@pytest.mark.asyncio
async def test_login_rate_limiting_and_reset_on_success() -> None:
    config_mod, main_mod = _load_auth_modules()
    settings = config_mod.AuthServiceSettings(
        jwt_secret_key="unit-test-jwt-secret-key-32-bytes",
        login_rate_limit_max_attempts=3,
        login_rate_limit_window_seconds=120,
    )
    tenants, users = _build_seeded_store()
    session = _InMemoryAuthSession(tenants, users)
    redis = _RateLimitRedis()

    app = main_mod.create_app(
        settings,
        redis_client=redis,
        db_session_factory=lambda: session,
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        for _ in range(3):
            res = await client.post(
                "/api/v1/auth/login",
                json={
                    "tenant_slug": "bistro-istanbul",
                    "email": "waiter@bistro.local",
                    "password": "WrongPassword!",
                },
            )
            assert res.status_code == 401

        blocked = await client.post(
            "/api/v1/auth/login",
            json={
                "tenant_slug": "bistro-istanbul",
                "email": "waiter@bistro.local",
                "password": DEFAULT_DEMO_PASSWORD,
            },
        )
        assert blocked.status_code == 429
        assert "Too many failed login attempts" in blocked.json()["detail"]

        # Simulate TTL expiration -> valid login succeeds and clears counter.
        await redis.delete("login_fail:127.0.0.1:bistro-istanbul:waiter@bistro.local")
        ok = await client.post(
            "/api/v1/auth/login",
            json={
                "tenant_slug": "bistro-istanbul",
                "email": "waiter@bistro.local",
                "password": DEFAULT_DEMO_PASSWORD,
            },
        )
        assert ok.status_code == 200
        assert "login_fail:127.0.0.1:bistro-istanbul:waiter@bistro.local" not in redis.store


@pytest.mark.asyncio
async def test_refresh_token_rotation_and_rejection() -> None:
    config_mod, main_mod = _load_auth_modules()
    settings = config_mod.AuthServiceSettings(
        jwt_secret_key="unit-test-jwt-secret-key-32-bytes",
    )
    tenants, users = _build_seeded_store()
    session = _InMemoryAuthSession(tenants, users)
    redis = _RateLimitRedis()

    app = main_mod.create_app(
        settings,
        redis_client=redis,
        db_session_factory=lambda: session,
    )

    bistro_waiter = next(u for u in users if u.email == "waiter@bistro.local")
    access_instead_of_refresh = create_access_token(
        user_id=bistro_waiter.id,
        tenant_id=bistro_waiter.tenant_id,
        role=UserRole.WAITER,
        settings=settings,
    )
    expired_refresh = create_refresh_token(
        user_id=bistro_waiter.id,
        tenant_id=bistro_waiter.tenant_id,
        role=UserRole.WAITER,
        settings=settings,
        expires_delta=timedelta(seconds=-10),
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        login_res = await client.post(
            "/api/v1/auth/login",
            json={
                "tenant_slug": "bistro-istanbul",
                "email": "waiter@bistro.local",
                "password": DEFAULT_DEMO_PASSWORD,
            },
        )
        assert login_res.status_code == 200
        old_refresh = login_res.json()["refresh_token"]
        old_jti = decode_jwt_token(old_refresh, expected_type="refresh", settings=settings).jti

        refresh_res = await client.post(
            "/api/v1/auth/refresh",
            json={"refresh_token": old_refresh},
        )
        assert refresh_res.status_code == 200
        rotated = refresh_res.json()
        assert rotated["token_type"] == "bearer"
        assert rotated["refresh_token"] != old_refresh
        assert f"revoked_jti:{old_jti}" in redis.store

        # Reusing the rotated refresh token must fail with 401.
        replay_res = await client.post(
            "/api/v1/auth/refresh",
            json={"refresh_token": old_refresh},
        )
        assert replay_res.status_code == 401

        # Access token or expired refresh token must fail with 401.
        assert (
            await client.post(
                "/api/v1/auth/refresh",
                json={"refresh_token": access_instead_of_refresh},
            )
        ).status_code == 401
        assert (
            await client.post(
                "/api/v1/auth/refresh",
                json={"refresh_token": expired_refresh},
            )
        ).status_code == 401


@pytest.mark.asyncio
async def test_staff_user_crud_rbac_kvkk_anonymization_and_tenant_isolation() -> None:
    config_mod, main_mod = _load_auth_modules()
    settings = config_mod.AuthServiceSettings(
        jwt_secret_key="unit-test-jwt-secret-key-32-bytes",
    )
    tenants, users = _build_seeded_store()
    session = _InMemoryAuthSession(tenants, users)
    redis = _RateLimitRedis()

    app = main_mod.create_app(
        settings,
        redis_client=redis,
        db_session_factory=lambda: session,
    )

    bistro_tenant = next(t for t in tenants if t.slug == "bistro-istanbul")
    aegean_waiter = next(u for u in users if u.email == "waiter@aegean.local")

    def token_for(email: str) -> str:
        u = next(user for user in users if user.email == email)
        return create_access_token(
            user_id=u.id,
            tenant_id=u.tenant_id,
            role=u.role,
            settings=settings,
        )

    manager_token = token_for("manager@bistro.local")

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Non-manager roles receive 403 Forbidden across all /users endpoints.
        for non_mgr_email in ("waiter@bistro.local", "chef@bistro.local", "cashier@bistro.local"):
            headers = {"Authorization": f"Bearer {token_for(non_mgr_email)}"}
            assert (await client.get("/api/v1/auth/users", headers=headers)).status_code == 403
            assert (
                await client.post(
                    "/api/v1/auth/users",
                    headers=headers,
                    json={
                        "full_name": "Blocked Staff",
                        "email": "blocked@bistro.local",
                        "role": "waiter",
                        "password": "Password123!",
                    },
                )
            ).status_code == 403

        mgr_headers = {"Authorization": f"Bearer {manager_token}"}

        # List users -> only Bistro Istanbul's 4 users, never Aegean Kitchen's users.
        list_res = await client.get("/api/v1/auth/users", headers=mgr_headers)
        assert list_res.status_code == 200
        listed_emails = {item["email"] for item in list_res.json()["items"]}
        assert len(listed_emails) == 4
        assert "waiter@aegean.local" not in listed_emails
        assert all("password_hash" not in item for item in list_res.json()["items"])

        # Create staff -> 201 Created, Argon2id hashed, USER_CREATED audit logged.
        create_res = await client.post(
            "/api/v1/auth/users",
            headers=mgr_headers,
            json={
                "full_name": "Deniz Yazar",
                "email": "  NewWaiter@Bistro.Local ",
                "role": "waiter",
                "password": "StrongStaffPassword1!",
            },
        )
        assert create_res.status_code == 201
        created = create_res.json()
        assert created["email"] == "newwaiter@bistro.local"
        assert created["role"] == "waiter"
        assert "password_hash" not in created
        created_id = UUID(created["id"])

        stored_new_user = next(u for u in users if u.id == created_id)
        assert stored_new_user.tenant_id == bistro_tenant.id
        assert stored_new_user.password_hash.startswith("$argon2id$")
        assert verify_password("StrongStaffPassword1!", stored_new_user.password_hash) is True

        # Duplicate email in same tenant -> 409 Conflict.
        dup_res = await client.post(
            "/api/v1/auth/users",
            headers=mgr_headers,
            json={
                "full_name": "Duplicate",
                "email": "newwaiter@bistro.local",
                "role": "waiter",
                "password": "StrongStaffPassword1!",
            },
        )
        assert dup_res.status_code == 409

        # Invalid role -> 422 Unprocessable Entity.
        bad_role = await client.post(
            "/api/v1/auth/users",
            headers=mgr_headers,
            json={
                "full_name": "Bad Role",
                "email": "badrole@bistro.local",
                "role": "superadmin",
                "password": "StrongStaffPassword1!",
            },
        )
        assert bad_role.status_code == 422

        # Cross-tenant delete attempt -> 404 Not Found.
        cross_del = await client.delete(
            f"/api/v1/auth/users/{aegean_waiter.id}",
            headers=mgr_headers,
        )
        assert cross_del.status_code == 404

        # Manager self-delete attempt -> 400 Bad Request.
        bistro_mgr = next(u for u in users if u.email == "manager@bistro.local")
        self_del = await client.delete(
            f"/api/v1/auth/users/{bistro_mgr.id}",
            headers=mgr_headers,
        )
        assert self_del.status_code == 400

        # Valid KVKK anonymization -> soft-deactivates & redacts PII.
        del_res = await client.delete(
            f"/api/v1/auth/users/{created_id}",
            headers=mgr_headers,
        )
        assert del_res.status_code == 200
        assert del_res.json()["is_active"] is False
        assert stored_new_user.is_active is False
        assert stored_new_user.full_name == "Deleted User"
        assert stored_new_user.email == f"anonymized-{created_id}@redacted.local"

    actions = [row["action"] for row in session.committed_audit_logs]
    assert "USER_CREATED" in actions
    assert "USER_ANONYMIZED" in actions
