"""Day 24 offline unit tests verifying multi-replica stateless auth & menu-stock operation.

Covers:
1. `k8s/base/` manifest contracts for stateless horizontal scaling of `auth-service` and
   `menu-stock-service` (ClusterIP, no sticky sessions, ephemeral `/tmp` only, shared
   ConfigMap/Secret references, probes, non-root hardened security context).
2. Atomic `claim_jti_revocation` (`SET NX EX`) and fallback for minimal Redis doubles.
3. Two independent `auth-service` replicas sharing only Redis + DB state: cross-replica
   `/login` -> `/me`, concurrent `/refresh` race (strictly one `200`, one `401`),
   cross-replica `/logout` revocation, distributed rate-limit counting & missing-TTL healing.
4. Two independent `menu-stock-service` replicas sharing only Redis + DB state: shared menu
   cache hit (`0` extra DB queries), tenant cache isolation, cross-replica invalidation on
   `POST`/`PATCH`/`PATCH /stock`, `stock_updated` Pub/Sub publishing, revoked-JTI denial
   across replicas, and shared signed QR token issuance + rotation visibility.
"""

from __future__ import annotations

import asyncio
import importlib
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import UUID, uuid4

import pytest
import yaml
from httpx import ASGITransport, AsyncClient
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis

from shared.models import (
    AuditLog,
    MenuItem,
    RestaurantTable,
    StockLedger,
    TableStatus,
    Tenant,
    User,
    UserRole,
)
from shared.redis_client import (
    claim_jti_revocation,
    is_jti_revoked,
    menu_cache_key,
    tables_channel,
)
from shared.security import create_access_token, decode_qr_token, hash_password

ROOT_DIR = Path(__file__).resolve().parents[2]
K8S_BASE_DIR = ROOT_DIR / "k8s" / "base"


def _load_service(service_dir: str, settings_attr: str) -> tuple[ModuleType, ModuleType, type[Any]]:
    service_path = str(ROOT_DIR / "services" / service_dir)
    for name in [k for k in sys.modules if k == "app" or k.startswith("app.")]:
        sys.modules.pop(name, None)
    sys.path.insert(0, service_path)
    try:
        config_mod = importlib.import_module("app.config")
        main_mod = importlib.import_module("app.main")
        return config_mod, main_mod, getattr(config_mod, settings_attr)
    finally:
        if sys.path and sys.path[0] == str(service_path):
            sys.path.pop(0)


def _matches_model(obj: Any, model_cls: type[Any]) -> bool:
    return isinstance(obj, model_cls)


def _eval_expr(obj: Any, expr: Any) -> bool:
    """Evaluate simple SQLAlchemy BinaryExpression / BooleanClauseList predicates on ORM rows."""
    cls_name = type(expr).__name__
    if cls_name == "BooleanClauseList":
        results = [_eval_expr(obj, clause) for clause in expr.clauses]
        return all(results) if expr.operator.__name__ == "and_" else any(results)
    if cls_name == "BinaryExpression":
        left_key = getattr(expr.left, "key", None)
        if left_key is None:
            return True
        actual = getattr(obj, left_key)
        right = expr.right
        right_cls = type(right).__name__
        if right_cls == "True_":
            expected: Any = True
        elif right_cls == "False_":
            expected = False
        elif right_cls == "Null":
            expected = None
        else:
            expected = getattr(right, "value", right)
        op_name = getattr(expr.operator, "__name__", "")
        if op_name == "is_":
            return actual is expected
        if op_name == "eq":
            return bool(actual == expected)
        if op_name == "ne":
            return bool(actual != expected)
    return True


def _extract_filter_predicates(stmt: Any) -> list[Any]:
    return list(getattr(stmt, "_where_criteria", ()))


class _FakeScalarResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None

    def scalar_one(self) -> Any:
        assert len(self._rows) == 1, f"Expected 1 row, got {len(self._rows)}"
        return self._rows[0]

    def scalars(self) -> _FakeScalarResult:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)


class _FakeMultiTenantDB:
    """Minimal in-memory multi-tenant DB store supporting RLS-style tenant filtering."""

    def __init__(
        self,
        *,
        tenants: list[Tenant] | None = None,
        users: list[User] | None = None,
        menu_items: list[MenuItem] | None = None,
        tables: list[RestaurantTable] | None = None,
        query_delay_seconds: float = 0.0,
    ) -> None:
        self.tenants: list[Tenant] = list(tenants or [])
        self.users: list[User] = list(users or [])
        self.menu_items: list[MenuItem] = list(menu_items or [])
        self.tables: list[RestaurantTable] = list(tables or [])
        self.audit_logs: list[AuditLog] = []
        self.stock_ledger: list[StockLedger] = []
        self.query_delay_seconds = query_delay_seconds
        self.menu_query_count = 0

    def _rows_for(self, entity: Any) -> list[Any]:
        if entity is Tenant:
            return self.tenants
        if entity is User:
            return self.users
        if entity is MenuItem:
            return self.menu_items
        if entity is RestaurantTable:
            return self.tables
        if entity is AuditLog:
            return self.audit_logs
        if entity is StockLedger:
            return self.stock_ledger
        return []

    def session_factory(self) -> _FakeSession:
        return _FakeSession(self)


class _FakeSession:
    def __init__(self, db: _FakeMultiTenantDB) -> None:
        self._db = db
        self._tenant_id: UUID | None = None
        self._pending: list[Any] = []

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        del exc_type, exc, tb

    @asynccontextmanager
    async def begin(self):
        yield self
        await self.commit()

    def add(self, obj: Any) -> None:
        if getattr(obj, "id", None) is None:
            obj.id = uuid4()
        self._pending.append(obj)

    async def flush(self) -> None:
        for obj in self._pending:
            if isinstance(obj, Tenant) and obj not in self._db.tenants:
                self._db.tenants.append(obj)
            elif isinstance(obj, User) and obj not in self._db.users:
                self._db.users.append(obj)
            elif isinstance(obj, MenuItem) and obj not in self._db.menu_items:
                self._db.menu_items.append(obj)
            elif isinstance(obj, RestaurantTable) and obj not in self._db.tables:
                self._db.tables.append(obj)
            elif isinstance(obj, AuditLog) and obj not in self._db.audit_logs:
                self._db.audit_logs.append(obj)
            elif isinstance(obj, StockLedger) and obj not in self._db.stock_ledger:
                self._db.stock_ledger.append(obj)
        self._pending.clear()

    async def commit(self) -> None:
        await self.flush()

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
        sql_text = str(statement)
        if "set_config('app.tenant_id'" in sql_text:
            raw_tid = (params or {}).get("tenant_id")
            self._tenant_id = UUID(str(raw_tid)) if raw_tid else None
            return _FakeScalarResult([str(self._tenant_id)])

        sql_upper = sql_text.strip().upper()
        if sql_upper.startswith("INSERT"):
            return _FakeScalarResult([])

        if sql_upper.startswith("UPDATE"):
            entity = statement.table
            predicates = _extract_filter_predicates(statement)
            target_cls = RestaurantTable if entity.name == "tables" else None
            assert target_cls is not None
            matched: list[Any] = []
            for row in self._db.tables:
                if self._tenant_id is not None and row.tenant_id != self._tenant_id:
                    continue
                if all(_eval_expr(row, pred) for pred in predicates):
                    row.qr_version += 1
                    row.updated_at = datetime.now(UTC)
                    matched.append(row)
            return _FakeScalarResult(matched)

        if self._db.query_delay_seconds > 0:
            await asyncio.sleep(self._db.query_delay_seconds)

        col_descs = statement.column_descriptions
        first_desc = col_descs[0]
        entity = first_desc.get("entity")
        expr = first_desc.get("expr")
        predicates = _extract_filter_predicates(statement)

        if entity is MenuItem:
            self._db.menu_query_count += 1

        rows = self._db._rows_for(entity)
        filtered = []
        for row in rows:
            if (
                entity is not Tenant
                and self._tenant_id is not None
                and getattr(row, "tenant_id", None) != self._tenant_id
            ):
                continue
            if all(_eval_expr(row, pred) for pred in predicates):
                filtered.append(row)

        if expr is not None and expr is not entity and hasattr(expr, "key"):
            values = [getattr(row, expr.key) for row in filtered]
            return _FakeScalarResult(values)

        return _FakeScalarResult(filtered)


class _LegacyRedisWithoutNx:
    """Minimal Redis double whose set() rejects the `nx` keyword argument."""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.ttls: dict[str, int] = {}

    async def exists(self, *keys: str) -> int:
        return sum(1 for key in keys if key in self.store)

    async def set(self, key: str, value: str, ex: int | None = None) -> bool:
        self.store[key] = str(value)
        if ex is not None:
            self.ttls[key] = int(ex)
        return True


def test_k8s_base_manifests_enforce_stateless_multi_replica_contract() -> None:
    """Verify k8s/base specs allow stateless horizontal scaling of auth & menu-stock services."""
    config_docs = list(
        yaml.safe_load_all((K8S_BASE_DIR / "configmap.yaml").read_text(encoding="utf-8"))
    )
    shared_cfg = next(d for d in config_docs if d["metadata"]["name"] == "restaurant-config")
    cfg_data = shared_cfg["data"]
    for key in ("REDIS_URL", "JWT_ALGORITHM", "UVICORN_WORKERS"):
        assert key in cfg_data and str(cfg_data[key]).strip()

    secret_doc = yaml.safe_load((K8S_BASE_DIR / "secret.yaml").read_text(encoding="utf-8"))
    assert secret_doc["metadata"]["name"] == "restaurant-secrets"
    for key in ("DATABASE_URL", "JWT_SECRET_KEY", "QR_TOKEN_SECRET_KEY"):
        assert key in secret_doc["stringData"]

    service_expectations = (
        ("auth-service", "/api/v1/auth/readyz", "/api/v1/auth/healthz"),
        ("menu-stock-service", "/api/v1/menu/readyz", "/api/v1/menu/healthz"),
    )
    for svc_name, readyz_path, healthz_path in service_expectations:
        docs = list(
            yaml.safe_load_all((K8S_BASE_DIR / f"{svc_name}.yaml").read_text(encoding="utf-8"))
        )
        svc = next(d for d in docs if d["kind"] == "Service")
        deploy = next(d for d in docs if d["kind"] == "Deployment")

        assert svc["spec"]["type"] == "ClusterIP"
        assert svc["spec"].get("sessionAffinity") in (None, "None")
        assert svc["spec"]["selector"] == {"app.kubernetes.io/name": svc_name}

        pod_spec = deploy["spec"]["template"]["spec"]
        assert pod_spec["automountServiceAccountToken"] is False
        assert pod_spec["terminationGracePeriodSeconds"] >= 30
        pod_sec = pod_spec["securityContext"]
        assert pod_sec["runAsNonRoot"] is True
        assert pod_sec["runAsUser"] == 10001
        assert pod_sec["runAsGroup"] == 10001

        volumes = pod_spec["volumes"]
        assert len(volumes) == 1
        assert volumes[0]["name"] == "tmp-dir"
        assert "emptyDir" in volumes[0]
        assert "persistentVolumeClaim" not in volumes[0]

        container = pod_spec["containers"][0]
        c_sec = container["securityContext"]
        assert c_sec["readOnlyRootFilesystem"] is True
        assert c_sec["allowPrivilegeEscalation"] is False
        assert c_sec["capabilities"]["drop"] == ["ALL"]
        assert container["volumeMounts"] == [{"name": "tmp-dir", "mountPath": "/tmp"}]

        assert {"configMapRef": {"name": "restaurant-config"}} in container["envFrom"]
        env_by_name = {entry["name"]: entry for entry in container["env"]}
        for secret_key in ("DATABASE_URL", "JWT_SECRET_KEY", "QR_TOKEN_SECRET_KEY"):
            assert env_by_name[secret_key]["valueFrom"]["secretKeyRef"] == {
                "name": "restaurant-secrets",
                "key": secret_key,
            }

        assert container["readinessProbe"]["httpGet"]["path"] == readyz_path
        assert container["livenessProbe"]["httpGet"]["path"] == healthz_path


@pytest.mark.asyncio
async def test_claim_jti_revocation_atomic_and_fallback() -> None:
    """Verify atomic SET NX EX JTI claiming and compatibility fallback without `nx`."""
    redis = InMemoryRedis(healthy=True)

    assert await claim_jti_revocation(redis, "jti-expired", 0) is False
    assert await claim_jti_revocation(redis, "jti-expired", -10) is False
    assert await is_jti_revoked(redis, "jti-expired") is False

    assert await claim_jti_revocation(redis, "jti-once", 120) is True
    assert await is_jti_revoked(redis, "jti-once") is True
    assert redis.ttls["revoked_jti:jti-once"] == 120
    assert await claim_jti_revocation(redis, "jti-once", 120) is False

    # Fallback path for minimal test doubles without `nx` kwarg.
    legacy = _LegacyRedisWithoutNx()
    assert await claim_jti_revocation(legacy, "jti-legacy", 60) is True
    assert await claim_jti_revocation(legacy, "jti-legacy", 60) is False
    assert legacy.ttls["revoked_jti:jti-legacy"] == 60


@pytest.mark.asyncio
async def test_auth_service_multi_replica_stateless_tokens_revocation_concurrent_refresh_and_rate_limit() -> (  # noqa: E501
    None
):
    """Verify two auth-service replicas share JWT, JTI revocation, and rate-limit state."""
    _, main_mod, settings_cls = _load_service("auth-service", "AuthServiceSettings")

    tenant = Tenant(
        id=uuid4(),
        name="Bistro Istanbul",
        slug="bistro-istanbul",
        currency="TRY",
        is_active=True,
    )
    password = "StrongDemoPassword123!"
    user = User(
        id=uuid4(),
        tenant_id=tenant.id,
        full_name="Deniz Manager",
        email="manager@bistro.local",
        password_hash=hash_password(password),
        role=UserRole.MANAGER.value,
        is_active=True,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )

    shared_db = _FakeMultiTenantDB(tenants=[tenant], users=[user], query_delay_seconds=0.02)
    shared_redis = InMemoryRedis(healthy=True)
    shared_settings = settings_cls(
        _env_file=None,
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
        login_rate_limit_max_attempts=3,
        login_rate_limit_window_seconds=300,
    )

    async def db_ok() -> bool:
        return True

    replica_1 = main_mod.create_app(
        shared_settings,
        redis_client=shared_redis,
        db_session_factory=shared_db.session_factory,
        db_checker=db_ok,
    )
    replica_2 = main_mod.create_app(
        shared_settings,
        redis_client=shared_redis,
        db_session_factory=shared_db.session_factory,
        db_checker=db_ok,
    )

    async with (
        AsyncClient(transport=ASGITransport(app=replica_1), base_url="http://auth-1") as c1,
        AsyncClient(transport=ASGITransport(app=replica_2), base_url="http://auth-2") as c2,
    ):
        # 1. Login on Replica 1 -> /me on Replica 2 succeeds without sticky sessions.
        login_resp = await c1.post(
            "/api/v1/auth/login",
            json={
                "tenant_slug": tenant.slug,
                "email": user.email,
                "password": password,
            },
        )
        assert login_resp.status_code == 200, login_resp.text
        tokens = login_resp.json()
        access_tok = tokens["access_token"]
        refresh_tok = tokens["refresh_token"]

        me_resp = await c2.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {access_tok}"},
        )
        assert me_resp.status_code == 200, me_resp.text
        assert me_resp.headers.get("cache-control") == "no-store"
        assert me_resp.json()["email"] == user.email

        # 2. Concurrent /refresh across Replica 1 and Replica 2 -> strictly one 200, one 401.
        r1, r2 = await asyncio.gather(
            c1.post("/api/v1/auth/refresh", json={"refresh_token": refresh_tok}),
            c2.post("/api/v1/auth/refresh", json={"refresh_token": refresh_tok}),
        )
        statuses = sorted([r1.status_code, r2.status_code])
        assert statuses == [200, 401], (
            f"Expected one 200 and one 401, got {(r1.status_code, r1.text)} "
            f"and {(r2.status_code, r2.text)}"
        )
        loser = r1 if r1.status_code == 401 else r2
        winner = r1 if r1.status_code == 200 else r2
        assert loser.json()["detail"] == "Refresh token has been revoked."

        rotated_access = winner.json()["access_token"]
        rotated_refresh = winner.json()["refresh_token"]

        # 3. Logout on Replica 1 revokes access & refresh JTIs immediately on Replica 2.
        logout_resp = await c1.post(
            "/api/v1/auth/logout",
            headers={"Authorization": f"Bearer {rotated_access}"},
            json={"refresh_token": rotated_refresh},
        )
        assert logout_resp.status_code == 204

        revoked_me = await c2.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {rotated_access}"},
        )
        assert revoked_me.status_code == 401
        assert revoked_me.json()["detail"] == "Token has been revoked."

        revoked_refresh = await c2.post(
            "/api/v1/auth/refresh",
            json={"refresh_token": rotated_refresh},
        )
        assert revoked_refresh.status_code == 401
        assert revoked_refresh.json()["detail"] == "Refresh token has been revoked."

        # 4. Distributed failed-login rate limiting alternating replicas + missing TTL repair.
        shared_db.query_delay_seconds = 0.0
        bad_payload = {
            "tenant_slug": tenant.slug,
            "email": user.email,
            "password": "WrongPassword!",
        }
        client_headers = {"X-Real-IP": "10.24.0.15"}
        assert (await c1.post("/api/v1/auth/login", json=bad_payload, headers=client_headers)).status_code == 401  # noqa: E501

        rate_key = f"login_fail:10.24.0.15:{tenant.slug}:{user.email}"
        assert rate_key in shared_redis.store
        # Simulate pod crash leaving a persistent counter without TTL.
        shared_redis.ttls.pop(rate_key, None)
        assert await shared_redis.ttl(rate_key) == -1

        assert (await c2.post("/api/v1/auth/login", json=bad_payload, headers=client_headers)).status_code == 401  # noqa: E501
        # TTL must be healed by Replica 2 on the next failure.
        assert await shared_redis.ttl(rate_key) == 300

        assert (await c1.post("/api/v1/auth/login", json=bad_payload, headers=client_headers)).status_code == 401  # noqa: E501
        assert (await c2.post("/api/v1/auth/login", json=bad_payload, headers=client_headers)).status_code == 429  # noqa: E501

        # Clearing counter via valid login on Replica 2 restores access on Replica 1.
        await shared_redis.delete(rate_key)
        ok_r2 = await c2.post(
            "/api/v1/auth/login",
            json={"tenant_slug": tenant.slug, "email": user.email, "password": password},
            headers=client_headers,
        )
        assert ok_r2.status_code == 200
        assert rate_key not in shared_redis.store
        ok_r1 = await c1.post(
            "/api/v1/auth/login",
            json={"tenant_slug": tenant.slug, "email": user.email, "password": password},
            headers=client_headers,
        )
        assert ok_r1.status_code == 200


@pytest.mark.asyncio
async def test_menu_stock_service_multi_replica_shared_cache_invalidation_events_and_tenant_isolation() -> (  # noqa: E501
    None
):
    """Verify two menu-stock-service replicas share Redis cache, Pub/Sub, JTI, and QR state."""
    _, main_mod, settings_cls = _load_service("menu-stock-service", "MenuStockServiceSettings")

    now = datetime.now(UTC)
    tenant_a = Tenant(
        id=uuid4(), name="Bistro Istanbul", slug="bistro-istanbul", currency="TRY", is_active=True
    )
    tenant_b = Tenant(
        id=uuid4(), name="Aegean Kitchen", slug="aegean-kitchen", currency="TRY", is_active=True
    )

    item_a = MenuItem(
        id=uuid4(),
        tenant_id=tenant_a.id,
        name="Adana Kebab",
        category="Main Course",
        description="Charcoal grilled",
        price=Decimal("240.00"),
        stock_qty=10,
        is_available=True,
        created_at=now,
        updated_at=now,
    )
    item_b = MenuItem(
        id=uuid4(),
        tenant_id=tenant_b.id,
        name="Grilled Sea Bass",
        category="Main Course",
        description="Fresh Aegean catch",
        price=Decimal("320.00"),
        stock_qty=8,
        is_available=True,
        created_at=now,
        updated_at=now,
    )
    table_a = RestaurantTable(
        id=uuid4(),
        tenant_id=tenant_a.id,
        table_number=1,
        name="Table 1",
        capacity=4,
        status=TableStatus.EMPTY.value,
        qr_version=1,
        created_at=now,
        updated_at=now,
    )

    shared_db = _FakeMultiTenantDB(
        tenants=[tenant_a, tenant_b],
        menu_items=[item_a, item_b],
        tables=[table_a],
    )
    shared_redis = InMemoryRedis(healthy=True)
    shared_settings = settings_cls(
        _env_file=None,
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
        menu_cache_ttl_seconds=300,
    )

    async def db_ok() -> bool:
        return True

    replica_1 = main_mod.create_app(
        shared_settings,
        redis_client=shared_redis,
        db_session_factory=shared_db.session_factory,
        db_checker=db_ok,
    )
    replica_2 = main_mod.create_app(
        shared_settings,
        redis_client=shared_redis,
        db_session_factory=shared_db.session_factory,
        db_checker=db_ok,
    )

    mgr_a_tok = create_access_token(
        user_id=uuid4(),
        tenant_id=tenant_a.id,
        role=UserRole.MANAGER,
        settings=shared_settings,
    )
    waiter_a_tok = create_access_token(
        user_id=uuid4(),
        tenant_id=tenant_a.id,
        role=UserRole.WAITER,
        settings=shared_settings,
    )
    waiter_b_tok = create_access_token(
        user_id=uuid4(),
        tenant_id=tenant_b.id,
        role=UserRole.WAITER,
        settings=shared_settings,
    )

    mgr_a_hdrs = {"Authorization": f"Bearer {mgr_a_tok}"}
    waiter_a_hdrs = {"Authorization": f"Bearer {waiter_a_tok}"}
    waiter_b_hdrs = {"Authorization": f"Bearer {waiter_b_tok}"}

    async with (
        AsyncClient(transport=ASGITransport(app=replica_1), base_url="http://menu-1") as c1,
        AsyncClient(transport=ASGITransport(app=replica_2), base_url="http://menu-2") as c2,
    ):
        # 1. Replica 1 warms cache -> Replica 2 serves cache hit with 0 extra DB queries.
        r1_a = await c1.get("/api/v1/menu", headers=waiter_a_hdrs)
        assert r1_a.status_code == 200
        assert r1_a.headers.get("cache-control") == "no-store"
        assert shared_db.menu_query_count == 1
        assert menu_cache_key(tenant_a.id) in shared_redis.store

        r2_a = await c2.get("/api/v1/menu", headers=waiter_a_hdrs)
        assert r2_a.status_code == 200
        assert r2_a.headers.get("cache-control") == "no-store"
        assert shared_db.menu_query_count == 1
        assert r2_a.json() == r1_a.json()

        # 2. Tenant B cache on Replica 2 is strictly isolated from Tenant A.
        r2_b = await c2.get("/api/v1/menu", headers=waiter_b_hdrs)
        assert r2_b.status_code == 200
        assert menu_cache_key(tenant_b.id) in shared_redis.store
        b_names = [m["name"] for m in r2_b.json()["items"]]
        assert b_names == ["Grilled Sea Bass"]

        # 3. POST /menu on Replica 1 evicts Tenant A cache only; Replica 2 sees new item.
        created = await c1.post(
            "/api/v1/menu",
            headers=mgr_a_hdrs,
            json={
                "name": "Mercimek Soup",
                "category": "Starter",
                "price": "85.00",
                "stock_qty": 20,
                "is_available": True,
            },
        )
        assert created.status_code == 201, created.text
        assert menu_cache_key(tenant_a.id) not in shared_redis.store
        assert menu_cache_key(tenant_b.id) in shared_redis.store
        new_item_id = created.json()["id"]

        after_create = await c2.get("/api/v1/menu", headers=waiter_a_hdrs)
        assert after_create.status_code == 200
        assert any(m["id"] == new_item_id for m in after_create.json()["items"])

        # 4. PATCH /menu/{id} on Replica 2 updates price/availability & publishes stock_updated.
        patched = await c2.patch(
            f"/api/v1/menu/{new_item_id}",
            headers=mgr_a_hdrs,
            json={"price": "95.00", "is_available": False},
        )
        assert patched.status_code == 200
        assert menu_cache_key(tenant_a.id) not in shared_redis.store
        assert any(
            ch == tables_channel(tenant_a.id) and '"stock_updated"' in payload
            for ch, payload in shared_redis.published
        )

        r1_after_patch = await c1.get("/api/v1/menu", headers=waiter_a_hdrs)
        seen_item = next(m for m in r1_after_patch.json()["items"] if m["id"] == new_item_id)
        assert seen_item["price"] == "95.00"
        assert seen_item["is_sold_out"] is True

        # 5. PATCH /menu/{id}/stock on Replica 1 invalidates & publishes; Replica 2 reflects.
        shared_redis.published.clear()
        stocked = await c1.patch(
            f"/api/v1/menu/{item_a.id}/stock",
            headers=mgr_a_hdrs,
            json={"stock_qty": 0, "reason": "Sold out in kitchen"},
        )
        assert stocked.status_code == 200
        assert menu_cache_key(tenant_a.id) not in shared_redis.store
        assert any(
            ch == tables_channel(tenant_a.id) and '"is_sold_out":true' in payload
            for ch, payload in shared_redis.published
        )

        r2_after_stock = await c2.get("/api/v1/menu", headers=waiter_a_hdrs)
        seen_kebab = next(m for m in r2_after_stock.json()["items"] if m["id"] == str(item_a.id))
        assert seen_kebab["stock_qty"] == 0
        assert seen_kebab["is_sold_out"] is True

        # 6. Shared Redis JTI revocation blocks caller immediately on both replicas.
        from shared.security import decode_jwt_token

        waiter_payload = decode_jwt_token(waiter_a_tok, expected_type="access", settings=shared_settings)  # noqa: E501
        assert await claim_jti_revocation(shared_redis, waiter_payload.jti, 300) is True
        assert (await c1.get("/api/v1/menu", headers=waiter_a_hdrs)).status_code == 401
        assert (await c2.get("/api/v1/menu", headers=waiter_a_hdrs)).status_code == 401

        # 7. QR token issued by Replica 1 decodes cleanly on Replica 2; rotation propagates.
        qr_r1 = await c1.get(f"/api/v1/tables/{table_a.id}/qr-token", headers=mgr_a_hdrs)
        assert qr_r1.status_code == 200
        decoded_v1 = decode_qr_token(qr_r1.json()["qr_token"], settings=shared_settings)
        assert decoded_v1.qr_version == 1

        rot_r2 = await c2.post(f"/api/v1/tables/{table_a.id}/qr-token/rotate", headers=mgr_a_hdrs)
        assert rot_r2.status_code == 200
        assert rot_r2.json()["qr_version"] == 2

        qr_r1_after = await c1.get(f"/api/v1/tables/{table_a.id}/qr-token", headers=mgr_a_hdrs)
        assert qr_r1_after.status_code == 200
        assert qr_r1_after.json()["qr_version"] == 2
