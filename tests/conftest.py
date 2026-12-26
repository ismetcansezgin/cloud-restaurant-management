"""Shared pytest fixtures for offline unit tests and isolated PostgreSQL integration tests.

Offline fixtures (`test_settings`, `make_access_token`, `make_auth_headers`, `fake_redis`)
require no external services and work in the fast `tests/unit` CI job.

Live database fixtures (`isolated_test_db`, `seeded_isolated_db`, `open_tenant_session`)
create a dedicated temporary PostgreSQL database, grant least-privilege DML access to the
`restaurant_app` (`NOSUPERUSER NOBYPASSRLS`) role, apply all Alembic migrations (`001` + `002`
RLS policies), yield the isolated engines/session factories, and drop the database on teardown.
If `DATABASE_ADMIN_URL` / `DATABASE_URL` are unset or PostgreSQL is unreachable, they skip cleanly.
"""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import pool, text
from sqlalchemy.engine.url import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

ROOT_DIR = Path(__file__).resolve().parents[1]
SERVICES_DIR = ROOT_DIR / "services"
for _path in (str(ROOT_DIR), str(SERVICES_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from shared.config import BaseServiceSettings  # noqa: E402
from shared.db import (  # noqa: E402
    create_db_engine,
    create_session_factory,
    tenant_session,
)
from shared.models import UserRole  # noqa: E402
from shared.security import create_access_token  # noqa: E402

_PG_IDENTIFIER_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")

TEST_JWT_SECRET = "unit-test-jwt-secret-key-32-bytes"
TEST_QR_SECRET = "unit-test-qr-secret-key-32-bytes"


class InMemoryRedis:
    """Async in-memory Redis double shared across microservice unit tests."""

    def __init__(self, *, healthy: bool = True) -> None:
        self.healthy = healthy
        self.closed = False
        self.store: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.queues: dict[str, list[str]] = {}
        self.published: list[tuple[str, str]] = []

    async def ping(self) -> bool:
        if not self.healthy:
            raise ConnectionError("Redis unavailable")
        return True

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def set(
        self,
        key: str,
        value: str,
        ex: int | None = None,
        nx: bool = False,
    ) -> bool:
        if nx and key in self.store:
            return False
        self.store[key] = str(value)
        if ex is not None:
            self.ttls[key] = int(ex)
        return True

    async def delete(self, *keys: str) -> int:
        deleted = 0
        for key in keys:
            if key in self.store:
                del self.store[key]
                self.ttls.pop(key, None)
                deleted += 1
        return deleted

    async def exists(self, *keys: str) -> int:
        return sum(1 for key in keys if key in self.store)

    async def incr(self, key: str) -> int:
        current = int(self.store.get(key, "0")) + 1
        self.store[key] = str(current)
        return current

    async def expire(self, key: str, seconds: int) -> bool:
        if key not in self.store:
            return False
        self.ttls[key] = int(seconds)
        return True

    async def ttl(self, key: str) -> int:
        if key not in self.store:
            return -2
        return self.ttls.get(key, -1)

    async def lpush(self, key: str, *values: str) -> int:
        bucket = self.queues.setdefault(key, [])
        for value in values:
            bucket.insert(0, str(value))
        return len(bucket)

    async def brpop(
        self,
        keys: list[str] | tuple[str, ...],
        timeout: int = 0,  # noqa: ASYNC109 - mirrors redis.asyncio.Redis.brpop signature
    ) -> tuple[str, str] | None:
        del timeout
        for key in keys:
            bucket = self.queues.get(key)
            if bucket:
                return key, bucket.pop()
        return None

    async def publish(self, channel: str, message: str) -> int:
        self.published.append((channel, str(message)))
        return 1

    async def aclose(self) -> None:
        self.closed = True


@dataclass(slots=True)
class IsolatedTestDB:
    """Container for a temporary Alembic-migrated PostgreSQL database with RLS enforced."""

    db_name: str
    admin_url: str
    app_url: str
    admin_engine: AsyncEngine
    app_engine: AsyncEngine
    admin_session_factory: async_sessionmaker[AsyncSession]
    app_session_factory: async_sessionmaker[AsyncSession]

    def tenant_session(self, tenant_id: UUID | str) -> Any:
        """Open a transaction-scoped RLS session bound to `tenant_id` as `restaurant_app`."""
        return tenant_session(self.app_session_factory, tenant_id)


def validate_pg_identifier(name: str) -> str:
    """Validate a PostgreSQL identifier to prevent unsafe DDL interpolation."""
    if not _PG_IDENTIFIER_RE.match(name):
        raise ValueError(f"Invalid PostgreSQL identifier: {name!r}")
    return name


def build_isolated_db_urls(
    admin_url: str,
    app_url: str,
    db_name: str,
) -> tuple[str, str, str, str]:
    """Derive maintenance, isolated admin, isolated app URLs, and validated app role name."""
    safe_db = validate_pg_identifier(db_name)
    parsed_admin = make_url(admin_url)
    parsed_app = make_url(app_url)
    app_role = validate_pg_identifier(parsed_app.username or "restaurant_app")

    maintenance_url = parsed_admin.set(database="postgres").render_as_string(hide_password=False)
    isolated_admin_url = parsed_admin.set(database=safe_db).render_as_string(hide_password=False)
    isolated_app_url = parsed_app.set(database=safe_db).render_as_string(hide_password=False)
    return maintenance_url, isolated_admin_url, isolated_app_url, app_role


def run_alembic_upgrade(admin_url: str) -> None:
    """Apply all Alembic migrations (`upgrade head`) against the isolated database."""
    env = os.environ.copy()
    env["DATABASE_ADMIN_URL"] = admin_url
    env["DATABASE_URL"] = admin_url
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=ROOT_DIR,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"Alembic upgrade head failed for isolated test DB (exit {result.returncode}):\n"
            f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
        )


async def _grant_app_role_privileges(
    isolated_admin_url: str,
    app_role: str,
) -> None:
    """Mirror `01_init_app_role.sh` schema & table DML grants on the isolated test database."""
    safe_role = validate_pg_identifier(app_role)
    ddl_engine = create_async_engine(
        isolated_admin_url,
        isolation_level="AUTOCOMMIT",
        poolclass=pool.NullPool,
    )
    try:
        async with ddl_engine.connect() as conn:
            await conn.execute(text("CREATE EXTENSION IF NOT EXISTS pgcrypto"))
            await conn.execute(text(f'GRANT USAGE ON SCHEMA public TO "{safe_role}"'))
            await conn.execute(
                text(
                    "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public "
                    f'TO "{safe_role}"'
                )
            )
            await conn.execute(
                text(f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "{safe_role}"')
            )
            await conn.execute(
                text(
                    "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
                    f'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO "{safe_role}"'
                )
            )
            await conn.execute(
                text(
                    "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
                    f'GRANT USAGE, SELECT ON SEQUENCES TO "{safe_role}"'
                )
            )
    finally:
        await ddl_engine.dispose()


async def _drop_isolated_database(maintenance_engine: AsyncEngine, db_name: str) -> None:
    """Terminate active sessions and drop the temporary test database cleanly."""
    safe_db = validate_pg_identifier(db_name)
    async with maintenance_engine.connect() as conn:
        await conn.execute(
            text(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = :db_name AND pid <> pg_backend_pid()"
            ),
            {"db_name": safe_db},
        )
        await conn.execute(text(f'DROP DATABASE IF EXISTS "{safe_db}"'))


# -----------------------------------------------------------------------------
# Offline / Unit Test Fixtures
# -----------------------------------------------------------------------------


@pytest.fixture
def test_jwt_secret() -> str:
    """Return a deterministic HS256 secret for unit tests."""
    return TEST_JWT_SECRET


@pytest.fixture
def test_qr_secret() -> str:
    """Return a deterministic QR signing secret for unit tests."""
    return TEST_QR_SECRET


@pytest.fixture
def test_settings(test_jwt_secret: str, test_qr_secret: str) -> BaseServiceSettings:
    """Return BaseServiceSettings pre-populated with deterministic test secrets."""
    return BaseServiceSettings(
        app_env="test",
        jwt_secret_key=test_jwt_secret,
        qr_token_secret_key=test_qr_secret,
    )


@pytest.fixture
def make_access_token(
    test_settings: BaseServiceSettings,
) -> Callable[..., str]:
    """Factory fixture issuing signed access JWTs for any role and tenant."""

    def _factory(
        *,
        user_id: UUID | None = None,
        tenant_id: UUID | None = None,
        role: UserRole | str = UserRole.WAITER,
        expires_delta: timedelta | None = None,
    ) -> str:
        return create_access_token(
            user_id=user_id or uuid4(),
            tenant_id=tenant_id or uuid4(),
            role=role,
            settings=test_settings,
            expires_delta=expires_delta,
        )

    return _factory


@pytest.fixture
def make_auth_headers(
    make_access_token: Callable[..., str],
) -> Callable[..., dict[str, str]]:
    """Factory fixture returning `Authorization: Bearer ...` headers for RBAC tests."""

    def _factory(
        *,
        user_id: UUID | None = None,
        tenant_id: UUID | None = None,
        role: UserRole | str = UserRole.WAITER,
        expires_delta: timedelta | None = None,
    ) -> dict[str, str]:
        token = make_access_token(
            user_id=user_id,
            tenant_id=tenant_id,
            role=role,
            expires_delta=expires_delta,
        )
        return {"Authorization": f"Bearer {token}"}

    return _factory


@pytest.fixture
def fake_redis() -> InMemoryRedis:
    """Return a fresh async in-memory Redis double for unit tests."""
    return InMemoryRedis(healthy=True)


# -----------------------------------------------------------------------------
# Live Integration Test Fixtures (Opt-in via Env Vars)
# -----------------------------------------------------------------------------


@pytest.fixture
def live_tls_base_url() -> str:
    """Return `LIVE_TLS_BASE_URL` or skip if no live Nginx TLS stack is configured."""
    base_url = os.getenv("LIVE_TLS_BASE_URL", "").strip().rstrip("/")
    if not base_url:
        pytest.skip("Set LIVE_TLS_BASE_URL (e.g. https://localhost) to run live TLS tests.")
    return base_url


@pytest_asyncio.fixture
async def isolated_test_db() -> AsyncIterator[IsolatedTestDB]:
    """Provision an isolated Alembic-migrated PostgreSQL 16 test DB with RLS enforced."""
    admin_url = os.getenv("DATABASE_ADMIN_URL", "").strip()
    app_url = os.getenv("DATABASE_URL", "").strip()
    if not admin_url or not app_url:
        pytest.skip(
            "Set DATABASE_ADMIN_URL and DATABASE_URL to run isolated PostgreSQL tests."
        )

    db_name = validate_pg_identifier(f"restaurant_saas_test_{uuid4().hex[:10]}")
    maintenance_url, isolated_admin_url, isolated_app_url, app_role = build_isolated_db_urls(
        admin_url,
        app_url,
        db_name,
    )

    maintenance_engine = create_async_engine(
        maintenance_url,
        isolation_level="AUTOCOMMIT",
        poolclass=pool.NullPool,
    )

    created = False
    admin_engine: AsyncEngine | None = None
    app_engine: AsyncEngine | None = None
    try:
        try:
            async with maintenance_engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
                await conn.execute(text(f'CREATE DATABASE "{db_name}"'))
                created = True
                await conn.execute(text(f'GRANT CONNECT ON DATABASE "{db_name}" TO "{app_role}"'))
        except Exception as exc:
            pytest.skip(f"PostgreSQL instance not reachable for isolated test DB: {exc}")

        await _grant_app_role_privileges(isolated_admin_url, app_role)
        await asyncio.to_thread(run_alembic_upgrade, isolated_admin_url)
        await _grant_app_role_privileges(isolated_admin_url, app_role)

        admin_engine = create_db_engine(isolated_admin_url)
        app_engine = create_db_engine(isolated_app_url)
        isolated = IsolatedTestDB(
            db_name=db_name,
            admin_url=isolated_admin_url,
            app_url=isolated_app_url,
            admin_engine=admin_engine,
            app_engine=app_engine,
            admin_session_factory=create_session_factory(admin_engine),
            app_session_factory=create_session_factory(app_engine),
        )
        yield isolated
    finally:
        if app_engine is not None:
            await app_engine.dispose()
        if admin_engine is not None:
            await admin_engine.dispose()
        if created:
            await _drop_isolated_database(maintenance_engine, db_name)
        await maintenance_engine.dispose()


@pytest_asyncio.fixture
async def seeded_isolated_db(isolated_test_db: IsolatedTestDB) -> IsolatedTestDB:
    """Return an isolated PostgreSQL test DB populated with both deterministic demo tenants."""
    from scripts.seed import seed_database

    async with isolated_test_db.admin_session_factory() as session:
        async with session.begin():
            await seed_database(session)
    return isolated_test_db


@pytest.fixture
def open_tenant_session(isolated_test_db: IsolatedTestDB) -> Callable[[UUID | str], Any]:
    """Return a helper opening a transaction-scoped RLS session on the isolated test DB."""
    return isolated_test_db.tenant_session
