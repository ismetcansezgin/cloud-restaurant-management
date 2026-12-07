"""Unit tests for auth-service /login, /me, /logout, RLS context binding, and audit logs."""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient

from shared.models import Tenant, User
from shared.security import decode_jwt_token, hash_password

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from scripts.seed import DEFAULT_DEMO_PASSWORD, build_seed_plan  # noqa: E402


class _FakeExecuteResult:
    def __init__(self, row: Any) -> None:
        self._row = row

    def scalar_one_or_none(self) -> Any:
        return self._row


class _InMemoryAuthSession:
    """AsyncSession double simulating RLS tenant binding and transactional audit commits."""

    def __init__(self, tenants: list[Tenant], users: list[User]) -> None:
        self._tenants = tenants
        self._users = users
        self.bound_tenant_id: str | None = None
        self.events: list[tuple[str, Any]] = []
        self._tx_audit_logs: list[dict[str, Any]] = []
        self.committed_audit_logs: list[dict[str, Any]] = []

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
        sql = str(statement)
        if "set_config('app.tenant_id'" in sql and params is not None:
            self.bound_tenant_id = str(params["tenant_id"])
            self.events.append(("set_tenant_context", self.bound_tenant_id))
            return _FakeExecuteResult(None)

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
            self.events.append(("insert_audit", params["action"]))
            return _FakeExecuteResult(None)

        column_descriptions = getattr(statement, "column_descriptions", None)
        entity = column_descriptions[0]["entity"] if column_descriptions else None

        if entity is Tenant:
            matched_tenant = self._match_tenant(statement)
            return _FakeExecuteResult(matched_tenant)

        if entity is User:
            self.events.append(("query_users", self.bound_tenant_id))
            matched_user = self._match_user(statement)
            return _FakeExecuteResult(matched_user)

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
                # SQLAlchemy `Column.is_(True)` produces BinaryExpression with True_() right side.
                values[col_name] = True
        return values

    def _match_tenant(self, statement: Any) -> Tenant | None:
        criteria = self._extract_criteria(statement)
        for tenant in self._tenants:
            if "slug" in criteria and tenant.slug != criteria["slug"]:
                continue
            if "id" in criteria and tenant.id != criteria["id"]:
                continue
            if criteria.get("is_active") is True and not tenant.is_active:
                continue
            return tenant
        return None

    def _match_user(self, statement: Any) -> User | None:
        # Simulate fail-closed PostgreSQL RLS on `users`.
        if self.bound_tenant_id is None:
            return None
        criteria = self._extract_criteria(statement)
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
            return user
        return None

    async def __aenter__(self) -> _InMemoryAuthSession:
        self.bound_tenant_id = None
        self._tx_audit_logs = []
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if exc_type is None:
            self.committed_audit_logs.extend(self._tx_audit_logs)
        self._tx_audit_logs = []
        self.bound_tenant_id = None

    def begin(self) -> _InMemoryAuthSession:
        return self


class _FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, tuple[str, int | None]] = {}

    async def ping(self) -> bool:
        return True

    async def set(self, key: str, value: str, ex: int | None = None) -> bool:
        self.store[key] = (value, ex)
        return True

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
    for t_spec in build_seed_plan():
        tenants.append(
            Tenant(
                id=t_spec.id,
                slug=t_spec.slug,
                name=t_spec.name,
                currency=t_spec.currency,
                tax_rate=t_spec.tax_rate,
                is_active=True,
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
                )
            )
    return tenants, users


@pytest.mark.asyncio
async def test_login_all_seeded_roles_binds_rls_and_issues_jwts() -> None:
    config_mod, main_mod = _load_auth_modules()
    settings = config_mod.AuthServiceSettings(
        jwt_secret_key="unit-test-jwt-secret-key-32-bytes",
    )
    tenants, users = _build_seeded_store()
    session = _InMemoryAuthSession(tenants, users)
    redis = _FakeRedis()

    app = main_mod.create_app(
        settings,
        redis_client=redis,
        db_session_factory=lambda: session,
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        for role_email, expected_role in (
            ("WAITER@BISTRO.LOCAL", "waiter"),
            ("chef@bistro.local", "chef"),
            ("cashier@bistro.local", "cashier"),
            ("manager@bistro.local", "manager"),
        ):
            session.events.clear()
            resp = await client.post(
                "/api/v1/auth/login",
                json={
                    "tenant_slug": "  Bistro-Istanbul  ",
                    "email": f"  {role_email} ",
                    "password": DEFAULT_DEMO_PASSWORD,
                },
            )
            assert resp.status_code == 200
            payload = resp.json()
            assert payload["token_type"] == "bearer"
            assert payload["expires_in"] == settings.jwt_access_token_expire_minutes * 60
            assert payload["user"]["tenant_slug"] == "bistro-istanbul"
            assert payload["user"]["tenant_name"] == "Bistro Istanbul"
            assert payload["user"]["role"] == expected_role
            assert payload["user"]["email"] == role_email.lower()

            decoded = decode_jwt_token(
                payload["access_token"],
                expected_type="access",
                settings=settings,
            )
            assert str(decoded.sub) == payload["user"]["id"]
            assert str(decoded.tenant_id) == payload["user"]["tenant_id"]
            assert decoded.role.value == expected_role

            # Ensure RLS tenant context was bound BEFORE querying `users`.
            rls_idx = next(
                i for i, (ev, _) in enumerate(session.events) if ev == "set_tenant_context"
            )
            user_idx = next(i for i, (ev, _) in enumerate(session.events) if ev == "query_users")
            assert rls_idx < user_idx

    succeeded = [
        row for row in session.committed_audit_logs if row["action"] == "LOGIN_SUCCEEDED"
    ]
    assert len(succeeded) == 4


@pytest.mark.asyncio
async def test_login_failures_cross_tenant_unknown_slug_and_inactive_user() -> None:
    config_mod, main_mod = _load_auth_modules()
    settings = config_mod.AuthServiceSettings(
        jwt_secret_key="unit-test-jwt-secret-key-32-bytes",
    )
    tenants, users = _build_seeded_store()
    # Mark Aegean chef inactive to verify inactive user rejection.
    aegean_chef = next(u for u in users if u.email == "chef@aegean.local")
    aegean_chef.is_active = False

    session = _InMemoryAuthSession(tenants, users)
    app = main_mod.create_app(
        settings,
        redis_client=_FakeRedis(),
        db_session_factory=lambda: session,
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Wrong password inside valid tenant -> 401 + LOGIN_FAILED committed
        resp_wrong = await client.post(
            "/api/v1/auth/login",
            json={
                "tenant_slug": "bistro-istanbul",
                "email": "waiter@bistro.local",
                "password": "WrongPassword!",
            },
        )
        assert resp_wrong.status_code == 401
        assert resp_wrong.json() == {"detail": "Invalid email, password, or restaurant code."}

        # 2. Cross-tenant email -> 401 + LOGIN_FAILED committed (never leaks Tenant A user)
        resp_cross = await client.post(
            "/api/v1/auth/login",
            json={
                "tenant_slug": "aegean-kitchen",
                "email": "waiter@bistro.local",
                "password": DEFAULT_DEMO_PASSWORD,
            },
        )
        assert resp_cross.status_code == 401
        assert resp_cross.json() == {"detail": "Invalid email, password, or restaurant code."}

        # 3. Inactive user -> 401 + LOGIN_FAILED committed
        resp_inactive = await client.post(
            "/api/v1/auth/login",
            json={
                "tenant_slug": "aegean-kitchen",
                "email": "chef@aegean.local",
                "password": DEFAULT_DEMO_PASSWORD,
            },
        )
        assert resp_inactive.status_code == 401
        assert resp_inactive.json() == {"detail": "Invalid email, password, or restaurant code."}

        # 4. Unknown tenant_slug -> 401 and ZERO audit_logs DB inserts (FK/RLS safe)
        count_before_unknown = len(session.committed_audit_logs)
        resp_unknown = await client.post(
            "/api/v1/auth/login",
            json={
                "tenant_slug": "nonexistent-bistro",
                "email": "waiter@bistro.local",
                "password": DEFAULT_DEMO_PASSWORD,
            },
        )
        assert resp_unknown.status_code == 401
        assert resp_unknown.json() == {"detail": "Invalid email, password, or restaurant code."}
        assert len(session.committed_audit_logs) == count_before_unknown

    failed_logs = [row for row in session.committed_audit_logs if row["action"] == "LOGIN_FAILED"]
    assert len(failed_logs) == 3
    assert failed_logs[0]["metadata"]["reason"] == "invalid_credentials"
    assert failed_logs[2]["metadata"]["reason"] == "inactive_user"


@pytest.mark.asyncio
async def test_me_and_logout_revoke_access_and_refresh_jtis() -> None:
    config_mod, main_mod = _load_auth_modules()
    settings = config_mod.AuthServiceSettings(
        jwt_secret_key="unit-test-jwt-secret-key-32-bytes",
    )
    tenants, users = _build_seeded_store()
    session = _InMemoryAuthSession(tenants, users)
    redis = _FakeRedis()

    app = main_mod.create_app(
        settings,
        redis_client=redis,
        db_session_factory=lambda: session,
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/api/v1/auth/me")).status_code == 401

        login_res = await client.post(
            "/api/v1/auth/login",
            json={
                "tenant_slug": "aegean-kitchen",
                "email": "manager@aegean.local",
                "password": DEFAULT_DEMO_PASSWORD,
            },
        )
        assert login_res.status_code == 200
        tokens = login_res.json()
        access = tokens["access_token"]
        refresh = tokens["refresh_token"]

        me_res = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {access}"})
        assert me_res.status_code == 200
        me_json = me_res.json()
        assert me_json["tenant_slug"] == "aegean-kitchen"
        assert me_json["tenant_name"] == "Aegean Kitchen"
        assert me_json["role"] == "manager"
        assert UUID(me_json["id"]) == UUID(tokens["user"]["id"])

        logout_res = await client.post(
            "/api/v1/auth/logout",
            headers={"Authorization": f"Bearer {access}"},
            json={"refresh_token": refresh},
        )
        assert logout_res.status_code == 204

        access_jti = decode_jwt_token(access, expected_type="access", settings=settings).jti
        refresh_jti = decode_jwt_token(refresh, expected_type="refresh", settings=settings).jti
        assert f"revoked_jti:{access_jti}" in redis.store
        assert f"revoked_jti:{refresh_jti}" in redis.store

        # Revoked access token is immediately rejected by /me.
        me_after = await client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {access}"},
        )
        assert me_after.status_code == 401
