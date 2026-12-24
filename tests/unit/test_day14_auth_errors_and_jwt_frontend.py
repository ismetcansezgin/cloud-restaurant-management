"""Day 14 offline unit tests for FR-8 auth error messages and Frontend JWT handling.

Covers `@Nizco07` Day 14 deliverables (`docs/IMPLEMENTATION_PLAN.md`):
1. FR-8 login error & anti-enumeration matrix (401 + 429 exact detail payloads).
2. FR-8 refresh & Bearer access JWT error matrix across all 4 HTTP microservices
   (`auth-service`, `menu-stock-service`, `order-service`, `billing-reports-service`),
   including `WWW-Authenticate: Bearer`, RBAC `403` messages, and CORS headers on errors.
3. Faithful simulation of `frontend/src/lib/apiClient.ts` + `AuthContext` invalid/expired
   JWT recovery (single-flight refresh rotation, concurrent 401 deduplication, expired/revoked
   refresh teardown, `skipAuthRecovery`, and KVKK deactivation handling) against live ASGI
   `auth-service`.
4. `realtime-gateway` `/ws` invalid/expired/revoked JWT close codes (`4401`) and rotated
   access token reconnection.
5. Read-only contract checks on `frontend/src/` auth & WebSocket client modules.
"""

from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import jwt
import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from starlette.websockets import WebSocketDisconnect
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis
from tests.integration.test_concurrent_stock_and_rls import load_service_modules
from tests.integration.test_tenant_isolation import (
    build_alg_none_jwt,
    build_tampered_tenant_jwt,
)
from tests.unit.test_day09_ws_isolation_suite import PubSubFakeRedis

from shared.auth import (
    CASHIER_ONLY_DETAIL,
    EXPIRED_ACCESS_TOKEN_DETAIL,
    INVALID_TOKEN_DETAIL,
    MANAGER_ONLY_DETAIL,
    MISSING_BEARER_DETAIL,
    REVOKED_TOKEN_DETAIL,
)
from shared.config import BaseServiceSettings
from shared.models import Tenant, User, UserRole
from shared.redis_client import revoked_jti_key
from shared.security import (
    create_access_token,
    create_qr_token,
    create_refresh_token,
    decode_jwt_token,
    hash_password,
)

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from scripts.seed import DEFAULT_DEMO_PASSWORD, build_seed_plan  # noqa: E402

EXPECTED_INVALID_LOGIN_DETAIL = "Invalid email, password, or restaurant code."
EXPECTED_RATE_LIMIT_DETAIL = "Too many failed login attempts. Please try again shortly."
EXPECTED_EXPIRED_REFRESH_DETAIL = "Refresh token has expired."
EXPECTED_INVALID_REFRESH_DETAIL = "Invalid refresh token."
EXPECTED_REVOKED_REFRESH_DETAIL = "Refresh token has been revoked."
EXPECTED_INACTIVE_SESSION_DETAIL = "User session is no longer active."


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


class _SharedAuthStore:
    """Thread/coroutine-safe backing store shared across per-request auth sessions."""

    def __init__(self, tenants: list[Tenant], users: list[User]) -> None:
        self.tenants = tenants
        self.users = users
        self.committed_audit_logs: list[dict[str, Any]] = []

    def session_factory(self) -> _IsolatedInMemoryAuthSession:
        return _IsolatedInMemoryAuthSession(self)


class _IsolatedInMemoryAuthSession:
    """Per-request AsyncSession double with isolated `bound_tenant_id` for concurrency tests."""

    def __init__(self, store: _SharedAuthStore) -> None:
        self._store = store
        self._pending: list[Any] = []
        self.bound_tenant_id: str | None = None
        self._tx_audit_logs: list[dict[str, Any]] = []

    def add(self, instance: Any) -> None:
        self._pending.append(instance)

    async def flush(self) -> None:
        for obj in self._pending:
            if isinstance(obj, User):
                if obj.id is None:
                    obj.id = uuid4()
                if obj not in self._store.users:
                    self._store.users.append(obj)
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
        for tenant in self._store.tenants:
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
        for user in self._store.users:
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

    async def __aenter__(self) -> _IsolatedInMemoryAuthSession:
        self.bound_tenant_id = None
        self._tx_audit_logs = []
        self._pending = []
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if exc_type is None:
            self._store.committed_audit_logs.extend(self._tx_audit_logs)
        else:
            self._pending.clear()
        self._tx_audit_logs = []
        self.bound_tenant_id = None

    def begin(self) -> _IsolatedInMemoryAuthSession:
        return self


def _build_seeded_store() -> _SharedAuthStore:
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
    return _SharedAuthStore(tenants, users)


class _FrontendApiClientError(Exception):
    """Mirror of `ApiClientError` in `frontend/src/lib/apiClient.ts`."""

    def __init__(self, status: int, detail: str, payload: dict[str, Any] | None = None) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.payload = payload


@dataclass
class _FrontendStorageMirror:
    """Mirror of `storage` in `frontend/src/lib/storage.ts`."""

    access_token: str | None = None
    refresh_token: str | None = None
    user: dict[str, Any] | None = None
    clear_calls: int = 0

    def set_tokens(self, access_token: str, refresh_token: str) -> None:
        self.access_token = access_token
        self.refresh_token = refresh_token

    def clear_session(self) -> None:
        self.access_token = None
        self.refresh_token = None
        self.user = None
        self.clear_calls += 1


@dataclass
class _FrontendApiClientMirror:
    """Faithful async mirror of `frontend/src/lib/apiClient.ts` interceptor behavior."""

    http: AsyncClient
    storage: _FrontendStorageMirror
    unauthorized_calls: int = 0
    refresh_requests_sent: int = 0
    _inflight_refresh: asyncio.Task[str | None] | None = field(default=None, init=False)

    def _on_unauthorized(self) -> None:
        self.storage.clear_session()
        self.unauthorized_calls += 1

    @staticmethod
    def _is_public_qr(url: str) -> bool:
        return "/qr/" in url

    @classmethod
    def _skip_auth_recovery(cls, url: str) -> bool:
        return (
            "/auth/login" in url
            or "/auth/refresh" in url
            or "/auth/logout" in url
            or cls._is_public_qr(url)
        )

    async def _do_refresh(self) -> str | None:
        refresh_token = self.storage.refresh_token
        if not refresh_token:
            self.storage.clear_session()
            return None

        self.refresh_requests_sent += 1
        resp = await self.http.post(
            "/api/v1/auth/refresh",
            json={"refresh_token": refresh_token},
        )
        if resp.status_code != 200:
            self.storage.clear_session()
            return None

        data = resp.json()
        self.storage.set_tokens(data["access_token"], data["refresh_token"])
        return str(data["access_token"])

    async def _refresh_access_token(self) -> str | None:
        if not self.storage.refresh_token:
            self.storage.clear_session()
            return None

        if self._inflight_refresh is None:

            async def _runner() -> str | None:
                try:
                    return await self._do_refresh()
                finally:
                    self._inflight_refresh = None

            self._inflight_refresh = asyncio.create_task(_runner())

        return await self._inflight_refresh

    async def request(
        self,
        method: str,
        url: str,
        *,
        json_body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        _retry: bool = False,
    ) -> Any:
        req_headers = dict(headers or {})
        if not self._is_public_qr(url) and "Authorization" not in req_headers:
            if self.storage.access_token:
                req_headers["Authorization"] = f"Bearer {self.storage.access_token}"

        resp = await self.http.request(method, url, json=json_body, headers=req_headers)
        if (
            resp.status_code == 401
            and not _retry
            and not self._skip_auth_recovery(url)
        ):
            next_token = await self._refresh_access_token()
            if next_token:
                retry_headers = dict(headers or {})
                retry_headers["Authorization"] = f"Bearer {next_token}"
                return await self.request(
                    method,
                    url,
                    json_body=json_body,
                    headers=retry_headers,
                    _retry=True,
                )
            self.storage.clear_session()
            self._on_unauthorized()

        if resp.status_code >= 400:
            payload = resp.json() if resp.content else None
            detail = (
                payload.get("detail")
                if isinstance(payload, dict) and isinstance(payload.get("detail"), str)
                else "Unexpected network error"
            )
            raise _FrontendApiClientError(resp.status_code, detail, payload)

        return resp.json() if resp.content else None


def _build_auth_app(
    store: _SharedAuthStore | None = None,
    redis: InMemoryRedis | None = None,
    *,
    max_attempts: int = 10,
) -> tuple[Any, Any, _SharedAuthStore, InMemoryRedis]:
    auth_cfg_cls, create_auth_app = load_service_modules("auth-service", "AuthServiceSettings")
    settings = auth_cfg_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
        login_rate_limit_max_attempts=max_attempts,
        login_rate_limit_window_seconds=300,
    )
    backing = store or _build_seeded_store()
    redis_client = redis or InMemoryRedis(healthy=True)
    app = create_auth_app(
        settings,
        redis_client=redis_client,
        db_session_factory=backing.session_factory,
    )
    return app, settings, backing, redis_client


@pytest.mark.asyncio
async def test_fr8_login_error_messages_anti_enumeration_and_rate_limit() -> None:
    store = _build_seeded_store()
    aegean_chef = next(u for u in store.users if u.email == "chef@aegean.local")
    aegean_chef.is_active = False

    inactive_tenant_id = uuid4()
    now = datetime.now(UTC)
    store.tenants.append(
        Tenant(
            id=inactive_tenant_id,
            slug="closed-bistro",
            name="Closed Bistro",
            currency="TRY",
            tax_rate=0.10,
            is_active=False,
            created_at=now,
            updated_at=now,
        )
    )
    store.users.append(
        User(
            id=uuid4(),
            tenant_id=inactive_tenant_id,
            full_name="Inactive Tenant Manager",
            email="manager@closed.local",
            password_hash=hash_password(DEFAULT_DEMO_PASSWORD),
            role=UserRole.MANAGER.value,
            is_active=True,
            created_at=now,
            updated_at=now,
        )
    )

    app, _, _, _ = _build_auth_app(store=store, max_attempts=3)

    failure_cases = [
        ("wrong_password", "bistro-istanbul", "waiter@bistro.local", "WrongPassword!"),
        ("unknown_email", "bistro-istanbul", "nobody@bistro.local", DEFAULT_DEMO_PASSWORD),
        ("cross_tenant_email", "aegean-kitchen", "waiter@bistro.local", DEFAULT_DEMO_PASSWORD),
        ("inactive_user", "aegean-kitchen", "chef@aegean.local", DEFAULT_DEMO_PASSWORD),
        ("unknown_tenant", "does-not-exist", "waiter@bistro.local", DEFAULT_DEMO_PASSWORD),
        ("inactive_tenant", "closed-bistro", "manager@closed.local", DEFAULT_DEMO_PASSWORD),
    ]

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for label, slug, email, password in failure_cases:
            res = await client.post(
                "/api/v1/auth/login",
                headers={"Origin": "https://localhost"},
                json={"tenant_slug": slug, "email": email, "password": password},
            )
            assert res.status_code == 401, f"{label} expected 401, got {res.status_code}"
            assert res.json() == {"detail": EXPECTED_INVALID_LOGIN_DETAIL}
            assert res.headers.get("access-control-allow-origin") == "https://localhost"
            raw = res.text.lower()
            assert "argon2" not in raw
            assert "traceback" not in raw
            assert "password_hash" not in raw

        # Trigger 3 failed attempts on a fresh email to hit the rate-limit threshold
        for _ in range(3):
            fail_res = await client.post(
                "/api/v1/auth/login",
                json={
                    "tenant_slug": "bistro-istanbul",
                    "email": "ratelimit@bistro.local",
                    "password": "BadPassword!",
                },
            )
            assert fail_res.status_code == 401

        blocked = await client.post(
            "/api/v1/auth/login",
            headers={"Origin": "http://localhost:5173"},
            json={
                "tenant_slug": "bistro-istanbul",
                "email": "ratelimit@bistro.local",
                "password": DEFAULT_DEMO_PASSWORD,
            },
        )
        assert blocked.status_code == 429
        assert blocked.json() == {"detail": EXPECTED_RATE_LIMIT_DETAIL}
        assert blocked.headers.get("access-control-allow-origin") == "http://localhost:5173"


@pytest.mark.asyncio
async def test_fr8_refresh_and_bearer_jwt_error_matrix_across_all_http_services() -> None:
    store = _build_seeded_store()
    redis = InMemoryRedis(healthy=True)
    revoked_access_jti = "day14-revoked-access-jti"
    revoked_refresh_jti = "day14-revoked-refresh-jti"
    redis.store[revoked_jti_key(revoked_access_jti)] = "1"
    redis.store[revoked_jti_key(revoked_refresh_jti)] = "1"

    auth_app, auth_settings, _, _ = _build_auth_app(store=store, redis=redis)
    menu_cfg, create_menu_app = load_service_modules(
        "menu-stock-service", "MenuStockServiceSettings"
    )
    order_cfg, create_order_app = load_service_modules("order-service", "OrderServiceSettings")
    billing_cfg, create_billing_app = load_service_modules(
        "billing-reports-service", "BillingReportsServiceSettings"
    )

    service_apps_and_paths = (
        (auth_app, "/api/v1/auth/me"),
        (
            create_menu_app(
                menu_cfg(jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET),
                redis_client=redis,
            ),
            "/api/v1/menu",
        ),
        (
            create_order_app(
                order_cfg(jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET),
                redis_client=redis,
            ),
            "/api/v1/orders/kds",
        ),
        (
            create_billing_app(
                billing_cfg(jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET),
                redis_client=redis,
            ),
            "/api/v1/bills/active",
        ),
    )

    bistro_waiter = next(u for u in store.users if u.email == "waiter@bistro.local")
    token_settings = BaseServiceSettings(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    wrong_secret_settings = BaseServiceSettings(
        jwt_secret_key="completely-different-secret-key-32b",
        qr_token_secret_key=TEST_QR_SECRET,
    )

    valid_access = create_access_token(
        user_id=bistro_waiter.id,
        tenant_id=bistro_waiter.tenant_id,
        role=UserRole.WAITER,
        settings=token_settings,
    )
    valid_refresh = create_refresh_token(
        user_id=bistro_waiter.id,
        tenant_id=bistro_waiter.tenant_id,
        role=UserRole.WAITER,
        settings=token_settings,
    )
    expired_access = create_access_token(
        user_id=bistro_waiter.id,
        tenant_id=bistro_waiter.tenant_id,
        role=UserRole.WAITER,
        settings=token_settings,
        expires_delta=timedelta(seconds=-30),
    )
    expired_refresh = create_refresh_token(
        user_id=bistro_waiter.id,
        tenant_id=bistro_waiter.tenant_id,
        role=UserRole.WAITER,
        settings=token_settings,
        expires_delta=timedelta(seconds=-30),
    )
    wrong_secret_access = create_access_token(
        user_id=bistro_waiter.id,
        tenant_id=bistro_waiter.tenant_id,
        role=UserRole.WAITER,
        settings=wrong_secret_settings,
    )
    wrong_secret_refresh = create_refresh_token(
        user_id=bistro_waiter.id,
        tenant_id=bistro_waiter.tenant_id,
        role=UserRole.WAITER,
        settings=wrong_secret_settings,
    )
    qr_token = create_qr_token(
        tenant_id=bistro_waiter.tenant_id,
        table_id=uuid4(),
        table_number=1,
        qr_version=1,
        settings=token_settings,
    )
    now = datetime.now(UTC)
    revoked_access = jwt.encode(
        {
            "sub": str(bistro_waiter.id),
            "tenant_id": str(bistro_waiter.tenant_id),
            "role": "waiter",
            "type": "access",
            "jti": revoked_access_jti,
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(minutes=15)).timestamp()),
        },
        TEST_JWT_SECRET,
        algorithm="HS256",
    )
    revoked_refresh = jwt.encode(
        {
            "sub": str(bistro_waiter.id),
            "tenant_id": str(bistro_waiter.tenant_id),
            "role": "waiter",
            "type": "refresh",
            "jti": revoked_refresh_jti,
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(days=1)).timestamp()),
        },
        TEST_JWT_SECRET,
        algorithm="HS256",
    )

    # 1. Refresh endpoint error matrix on auth-service
    refresh_cases = [
        ("expired_refresh", expired_refresh, EXPECTED_EXPIRED_REFRESH_DETAIL),
        ("malformed_refresh", "not.a.jwt", EXPECTED_INVALID_REFRESH_DETAIL),
        ("whitespace_refresh", "   ", EXPECTED_INVALID_REFRESH_DETAIL),
        ("wrong_secret_refresh", wrong_secret_refresh, EXPECTED_INVALID_REFRESH_DETAIL),
        (
            "tampered_refresh",
            build_tampered_tenant_jwt(valid_refresh, uuid4()),
            EXPECTED_INVALID_REFRESH_DETAIL,
        ),
        (
            "alg_none_refresh",
            build_alg_none_jwt(bistro_waiter.id, bistro_waiter.tenant_id, role="waiter"),
            EXPECTED_INVALID_REFRESH_DETAIL,
        ),
        ("access_as_refresh", valid_access, EXPECTED_INVALID_REFRESH_DETAIL),
        ("qr_as_refresh", qr_token, EXPECTED_INVALID_REFRESH_DETAIL),
        ("revoked_refresh", revoked_refresh, EXPECTED_REVOKED_REFRESH_DETAIL),
    ]

    async with AsyncClient(transport=ASGITransport(app=auth_app), base_url="http://test") as client:
        for label, token, expected_detail in refresh_cases:
            res = await client.post(
                "/api/v1/auth/refresh",
                headers={"Origin": "https://localhost"},
                json={"refresh_token": token},
            )
            assert res.status_code == 401, f"{label} expected 401, got {res.status_code}"
            assert res.json() == {"detail": expected_detail}
            assert res.headers.get("www-authenticate") == "Bearer"
            assert res.headers.get("access-control-allow-origin") == "https://localhost"

    # 2. Bearer JWT error matrix across all 4 HTTP services
    bearer_cases: list[tuple[str, dict[str, str], str]] = [
        ("missing_header", {}, MISSING_BEARER_DETAIL),
        ("basic_scheme", {"Authorization": "Basic dXNlcjpwYXNz"}, MISSING_BEARER_DETAIL),
        ("empty_bearer", {"Authorization": "Bearer   "}, MISSING_BEARER_DETAIL),
        (
            "expired_access",
            {"Authorization": f"Bearer {expired_access}"},
            EXPIRED_ACCESS_TOKEN_DETAIL,
        ),
        ("malformed_access", {"Authorization": "Bearer not.a.jwt"}, INVALID_TOKEN_DETAIL),
        (
            "wrong_secret_access",
            {"Authorization": f"Bearer {wrong_secret_access}"},
            INVALID_TOKEN_DETAIL,
        ),
        (
            "tampered_access",
            {"Authorization": f"Bearer {build_tampered_tenant_jwt(valid_access, uuid4())}"},
            INVALID_TOKEN_DETAIL,
        ),
        (
            "alg_none_access",
            {
                "Authorization": (
                    f"Bearer {build_alg_none_jwt(bistro_waiter.id, bistro_waiter.tenant_id)}"
                )
            },
            INVALID_TOKEN_DETAIL,
        ),
        ("refresh_as_access", {"Authorization": f"Bearer {valid_refresh}"}, INVALID_TOKEN_DETAIL),
        ("qr_as_access", {"Authorization": f"Bearer {qr_token}"}, INVALID_TOKEN_DETAIL),
        ("revoked_access", {"Authorization": f"Bearer {revoked_access}"}, REVOKED_TOKEN_DETAIL),
    ]

    for app, path in service_apps_and_paths:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            for label, hdrs, expected_detail in bearer_cases:
                req_headers = {**hdrs, "Origin": "https://localhost"}
                res = await client.get(path, headers=req_headers)
                assert res.status_code == 401, (
                    f"{path} ({label}) expected 401, got {res.status_code}"
                )
                assert res.json() == {"detail": expected_detail}
                assert res.headers.get("www-authenticate") == "Bearer"
                assert res.headers.get("access-control-allow-origin") == "https://localhost"

    # 3. RBAC 403 error messages on manager-only & cashier-only endpoints
    billing_app = service_apps_and_paths[3][0]
    role_tokens = {
        role: create_access_token(
            user_id=uuid4(),
            tenant_id=bistro_waiter.tenant_id,
            role=role,
            settings=auth_settings,
        )
        for role in (UserRole.WAITER, UserRole.CHEF, UserRole.CASHIER, UserRole.MANAGER)
    }

    async with AsyncClient(transport=ASGITransport(app=auth_app), base_url="http://test") as client:
        for non_mgr in (UserRole.WAITER, UserRole.CHEF, UserRole.CASHIER):
            res = await client.get(
                "/api/v1/auth/users",
                headers={
                    "Authorization": f"Bearer {role_tokens[non_mgr]}",
                    "Origin": "https://localhost",
                },
            )
            assert res.status_code == 403
            assert res.json() == {"detail": MANAGER_ONLY_DETAIL}
            assert res.headers.get("access-control-allow-origin") == "https://localhost"

    async with AsyncClient(
        transport=ASGITransport(app=billing_app), base_url="http://test"
    ) as client:
        for non_cashier in (UserRole.WAITER, UserRole.CHEF, UserRole.MANAGER):
            res = await client.post(
                "/api/v1/bills/close",
                headers={
                    "Authorization": f"Bearer {role_tokens[non_cashier]}",
                    "Origin": "https://localhost",
                },
                json={"table_id": str(uuid4()), "payment_method": "cash"},
            )
            assert res.status_code == 403
            assert res.json() == {"detail": CASHIER_ONLY_DETAIL}
            assert res.headers.get("access-control-allow-origin") == "https://localhost"


@pytest.mark.asyncio
async def test_frontend_api_client_recovers_expired_access_jwt_and_handles_concurrency() -> None:
    app, settings, store, redis = _build_auth_app()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        # 1. All 4 roles recover seamlessly from an expired access JWT via single refresh rotation
        for email, role in (
            ("waiter@bistro.local", UserRole.WAITER),
            ("chef@bistro.local", UserRole.CHEF),
            ("cashier@bistro.local", UserRole.CASHIER),
            ("manager@bistro.local", UserRole.MANAGER),
        ):
            storage = _FrontendStorageMirror()
            api = _FrontendApiClientMirror(http=http, storage=storage)
            login_res = await api.request(
                "POST",
                "/api/v1/auth/login",
                json_body={
                    "tenant_slug": "bistro-istanbul",
                    "email": email,
                    "password": DEFAULT_DEMO_PASSWORD,
                },
            )
            storage.set_tokens(login_res["access_token"], login_res["refresh_token"])
            storage.user = login_res["user"]

            user_obj = next(u for u in store.users if u.email == email)
            expired_access = create_access_token(
                user_id=user_obj.id,
                tenant_id=user_obj.tenant_id,
                role=role,
                settings=settings,
                expires_delta=timedelta(seconds=-5),
            )
            old_refresh = storage.refresh_token
            storage.access_token = expired_access

            me = await api.request("GET", "/api/v1/auth/me")
            assert me["email"] == email
            assert me["role"] == role.value
            assert api.refresh_requests_sent == 1
            assert api.unauthorized_calls == 0
            assert storage.access_token not in (None, expired_access)
            assert storage.refresh_token not in (None, old_refresh)

            # Old refresh token must now be revoked on backend
            replay = await http.post(
                "/api/v1/auth/refresh",
                json={"refresh_token": old_refresh},
            )
            assert replay.status_code == 401
            assert replay.json() == {"detail": EXPECTED_REVOKED_REFRESH_DETAIL}

        # 2. 5 concurrent /me requests with expired access JWT -> single-flight refresh once
        waiter = next(u for u in store.users if u.email == "waiter@bistro.local")
        concurrent_storage = _FrontendStorageMirror()
        concurrent_api = _FrontendApiClientMirror(http=http, storage=concurrent_storage)
        login_waiter = await concurrent_api.request(
            "POST",
            "/api/v1/auth/login",
            json_body={
                "tenant_slug": "bistro-istanbul",
                "email": "waiter@bistro.local",
                "password": DEFAULT_DEMO_PASSWORD,
            },
        )
        concurrent_storage.set_tokens(
            create_access_token(
                user_id=waiter.id,
                tenant_id=waiter.tenant_id,
                role=UserRole.WAITER,
                settings=settings,
                expires_delta=timedelta(seconds=-10),
            ),
            login_waiter["refresh_token"],
        )

        results = await asyncio.gather(
            *(concurrent_api.request("GET", "/api/v1/auth/me") for _ in range(5))
        )
        assert len(results) == 5
        assert all(item["email"] == "waiter@bistro.local" for item in results)
        assert concurrent_api.refresh_requests_sent == 1
        assert concurrent_api.unauthorized_calls == 0
        assert concurrent_storage.clear_calls == 0


@pytest.mark.asyncio
async def test_frontend_api_client_teardown_on_unrecoverable_jwt_and_kvkk_deactivation() -> None:
    app, settings, store, redis = _build_auth_app()
    waiter = next(u for u in store.users if u.email == "waiter@bistro.local")
    manager = next(u for u in store.users if u.email == "manager@bistro.local")

    expired_access = create_access_token(
        user_id=waiter.id,
        tenant_id=waiter.tenant_id,
        role=UserRole.WAITER,
        settings=settings,
        expires_delta=timedelta(seconds=-15),
    )
    expired_refresh = create_refresh_token(
        user_id=waiter.id,
        tenant_id=waiter.tenant_id,
        role=UserRole.WAITER,
        settings=settings,
        expires_delta=timedelta(seconds=-15),
    )
    valid_access = create_access_token(
        user_id=waiter.id,
        tenant_id=waiter.tenant_id,
        role=UserRole.WAITER,
        settings=settings,
    )
    valid_refresh = create_refresh_token(
        user_id=waiter.id,
        tenant_id=waiter.tenant_id,
        role=UserRole.WAITER,
        settings=settings,
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        # 1. Expired access + expired refresh -> session cleared, unauthorizedHandler fired once
        s1 = _FrontendStorageMirror(
            access_token=expired_access,
            refresh_token=expired_refresh,
            user={"email": waiter.email},
        )
        api1 = _FrontendApiClientMirror(http=http, storage=s1)
        with pytest.raises(_FrontendApiClientError) as exc1:
            await api1.request("GET", "/api/v1/auth/me")
        assert exc1.value.status == 401
        assert exc1.value.detail == EXPIRED_ACCESS_TOKEN_DETAIL
        assert api1.refresh_requests_sent == 1
        assert api1.unauthorized_calls == 1
        assert s1.access_token is None and s1.refresh_token is None and s1.user is None

        # 2. Tampered/revoked access + invalid/missing refresh -> teardown without infinite loop
        revoked_jti = decode_jwt_token(valid_access, expected_type="access", settings=settings).jti
        redis.store[revoked_jti_key(revoked_jti)] = "1"
        s2 = _FrontendStorageMirror(
            access_token=valid_access,
            refresh_token="invalid.jwt.token",
            user={"email": waiter.email},
        )
        api2 = _FrontendApiClientMirror(http=http, storage=s2)
        with pytest.raises(_FrontendApiClientError) as exc2:
            await api2.request("GET", "/api/v1/auth/me")
        assert exc2.value.status == 401
        assert exc2.value.detail == REVOKED_TOKEN_DETAIL
        assert api2.refresh_requests_sent == 1
        assert api2.unauthorized_calls == 1
        assert s2.access_token is None

        # 3. skipAuthRecovery: /auth/login (401) and /auth/logout (401) never invoke refresh
        s3 = _FrontendStorageMirror(access_token=expired_access, refresh_token=valid_refresh)
        api3 = _FrontendApiClientMirror(http=http, storage=s3)
        with pytest.raises(_FrontendApiClientError) as exc_login:
            await api3.request(
                "POST",
                "/api/v1/auth/login",
                json_body={
                    "tenant_slug": "bistro-istanbul",
                    "email": "waiter@bistro.local",
                    "password": "WrongPassword!",
                },
            )
        assert exc_login.value.status == 401
        assert exc_login.value.detail == EXPECTED_INVALID_LOGIN_DETAIL
        assert api3.refresh_requests_sent == 0
        assert api3.unauthorized_calls == 0

        with pytest.raises(_FrontendApiClientError) as exc_logout:
            await api3.request(
                "POST",
                "/api/v1/auth/logout",
                json_body={"refresh_token": valid_refresh},
            )
        assert exc_logout.value.status == 401
        assert exc_logout.value.detail == EXPIRED_ACCESS_TOKEN_DETAIL
        assert api3.refresh_requests_sent == 0
        assert api3.unauthorized_calls == 0

        # 4. KVKK staff deactivation/anonymization invalidates /me and /refresh immediately
        mgr_token = create_access_token(
            user_id=manager.id,
            tenant_id=manager.tenant_id,
            role=UserRole.MANAGER,
            settings=settings,
        )
        cashier = next(u for u in store.users if u.email == "cashier@bistro.local")
        cashier_login = await http.post(
            "/api/v1/auth/login",
            json={
                "tenant_slug": "bistro-istanbul",
                "email": cashier.email,
                "password": DEFAULT_DEMO_PASSWORD,
            },
        )
        assert cashier_login.status_code == 200
        cashier_tokens = cashier_login.json()

        anon_res = await http.delete(
            f"/api/v1/auth/users/{cashier.id}",
            headers={"Authorization": f"Bearer {mgr_token}"},
        )
        assert anon_res.status_code == 200

        s4 = _FrontendStorageMirror(
            access_token=cashier_tokens["access_token"],
            refresh_token=cashier_tokens["refresh_token"],
            user=cashier_tokens["user"],
        )
        api4 = _FrontendApiClientMirror(http=http, storage=s4)
        with pytest.raises(_FrontendApiClientError) as exc_kvkk:
            await api4.request("GET", "/api/v1/auth/me")
        assert exc_kvkk.value.status == 401
        assert exc_kvkk.value.detail == EXPECTED_INACTIVE_SESSION_DETAIL
        assert api4.refresh_requests_sent == 1
        assert api4.unauthorized_calls == 1
        assert s4.access_token is None and s4.refresh_token is None


@pytest.mark.asyncio
async def test_realtime_gateway_ws_jwt_errors_and_rotated_token_reconnect() -> None:
    app, auth_settings, store, auth_redis = _build_auth_app()
    ws_cfg_cls, create_ws_app = load_service_modules(
        "realtime-gateway", "RealtimeGatewaySettings"
    )
    ws_redis = PubSubFakeRedis(healthy=True)
    ws_app = create_ws_app(
        ws_cfg_cls(jwt_secret_key=TEST_JWT_SECRET, ws_idle_timeout_seconds=5),
        redis_client=ws_redis,
    )

    waiter = next(u for u in store.users if u.email == "waiter@bistro.local")
    token_settings = BaseServiceSettings(jwt_secret_key=TEST_JWT_SECRET)
    wrong_secret = BaseServiceSettings(jwt_secret_key="wrong-secret-key-at-least-32-bytes")

    valid_access = create_access_token(
        user_id=waiter.id,
        tenant_id=waiter.tenant_id,
        role=UserRole.WAITER,
        settings=token_settings,
    )
    expired_access = create_access_token(
        user_id=waiter.id,
        tenant_id=waiter.tenant_id,
        role=UserRole.WAITER,
        settings=token_settings,
        expires_delta=timedelta(seconds=-30),
    )
    valid_refresh = create_refresh_token(
        user_id=waiter.id,
        tenant_id=waiter.tenant_id,
        role=UserRole.WAITER,
        settings=token_settings,
    )
    wrong_secret_access = create_access_token(
        user_id=waiter.id,
        tenant_id=waiter.tenant_id,
        role=UserRole.WAITER,
        settings=wrong_secret,
    )
    revoked_jti = "day14-ws-revoked-jti"
    ws_redis.store[revoked_jti_key(revoked_jti)] = "1"
    now = datetime.now(UTC)
    revoked_ws_access = jwt.encode(
        {
            "sub": str(waiter.id),
            "tenant_id": str(waiter.tenant_id),
            "role": "waiter",
            "type": "access",
            "jti": revoked_jti,
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(minutes=15)).timestamp()),
        },
        TEST_JWT_SECRET,
        algorithm="HS256",
    )

    # Rotate via auth-service /refresh to obtain a fresh access JWT
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        refresh_res = await http.post(
            "/api/v1/auth/refresh",
            json={"refresh_token": valid_refresh},
        )
        assert refresh_res.status_code == 200
        rotated_access = refresh_res.json()["access_token"]

    bad_ws_paths = [
        "/ws?channels=tables,kds",
        f"/ws?token={expired_access}&channels=tables,kds",
        "/ws?token=malformed.jwt&channels=tables,kds",
        f"/ws?token={build_tampered_tenant_jwt(valid_access, uuid4())}&channels=tables,kds",
        f"/ws?token={build_alg_none_jwt(waiter.id, waiter.tenant_id, role='waiter')}&channels=kds",
        f"/ws?token={wrong_secret_access}&channels=tables,kds",
        f"/ws?token={valid_refresh}&channels=tables,kds",
        f"/ws?token={revoked_ws_access}&channels=tables,kds",
    ]

    with TestClient(ws_app) as client:
        for ws_path in bad_ws_paths:
            with pytest.raises(WebSocketDisconnect) as exc_info:
                with client.websocket_connect(ws_path):
                    pass
            assert exc_info.value.code in (4401, 1006)

        with client.websocket_connect(
            f"/ws?token={rotated_access}&channels=tables,kds"
        ) as ws:
            hello = ws.receive_json()
            assert hello["type"] == "connected"
            assert hello["tenant_id"] == str(waiter.tenant_id)
            assert set(hello["channels"]) == {"tables", "kds"}


def test_frontend_source_auth_and_jwt_error_contracts() -> None:
    api_client_src = (ROOT_DIR / "frontend" / "src" / "lib" / "apiClient.ts").read_text(
        encoding="utf-8"
    )
    auth_ctx_src = (ROOT_DIR / "frontend" / "src" / "context" / "AuthContext.tsx").read_text(
        encoding="utf-8"
    )
    auth_lib_src = (ROOT_DIR / "frontend" / "src" / "lib" / "auth.ts").read_text(
        encoding="utf-8"
    )
    ws_client_src = (ROOT_DIR / "frontend" / "src" / "lib" / "wsClient.ts").read_text(
        encoding="utf-8"
    )

    assert '"/auth/refresh"' in api_client_src
    assert '"/auth/login"' in api_client_src
    assert '"/auth/logout"' in api_client_src
    assert "inflightRefresh" in api_client_src
    assert "_retry" in api_client_src
    assert "unauthorizedHandler?.()" in api_client_src
    assert "payload?.detail" in api_client_src

    assert "registerUnauthorizedHandler" in auth_ctx_src
    assert "error.status === 401 || error.status === 403" in auth_ctx_src
    assert 'navigate("/login", { replace: true })' in auth_ctx_src

    assert "error.detail" in auth_lib_src
    assert "formatLoginError" in auth_lib_src

    assert "WS_CLOSE_CODE_UNAUTHORIZED = 4401" in ws_client_src
    assert "WS_CLOSE_CODE_FORBIDDEN_CHANNEL = 4403" in ws_client_src
    assert "shouldAttemptReconnect" in ws_client_src
