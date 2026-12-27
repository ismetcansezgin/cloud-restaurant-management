"""Day 24 live PostgreSQL 16 (RLS) + Redis integration tests for multi-replica statelessness.

Verifies two independent `auth-service` replicas and two independent `menu-stock-service`
replicas running against separate connection pools (`restaurant_app` `NOSUPERUSER NOBYPASSRLS`)
and separate Redis clients (or a single shared `InMemoryRedis` fallback when `REDIS_URL` is
unset/unreachable).
"""

from __future__ import annotations

import asyncio
import importlib
import os
import sys
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from scripts.seed import DEFAULT_DEMO_PASSWORD
from sqlalchemy import select
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis, IsolatedTestDB

from shared.db import create_db_engine, create_session_factory
from shared.models import RestaurantTable, Tenant, User, UserRole
from shared.qr_protection import verify_qr_table_access
from shared.redis_client import (
    claim_jti_revocation,
    close_redis,
    create_redis_client,
    menu_cache_key,
    revoked_jti_key,
)
from shared.security import create_access_token, decode_jwt_token

ROOT_DIR = Path(__file__).resolve().parents[2]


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


async def _open_replica_redis_pair() -> tuple[Any, Any, bool]:
    """Return two independent Redis clients when REDIS_URL is live, else a shared in-memory fake."""
    redis_url = os.getenv("REDIS_URL", "").strip()
    if redis_url:
        r1 = create_redis_client(redis_url)
        r2 = create_redis_client(redis_url)
        try:
            await r1.ping()
            await r2.ping()
            return r1, r2, True
        except Exception:
            await close_redis(r1)
            await close_redis(r2)
    shared = InMemoryRedis(healthy=True)
    return shared, shared, False


async def _load_tenants(isolated_db: IsolatedTestDB) -> dict[str, Tenant]:
    async with isolated_db.admin_session_factory() as session:
        rows = (await session.execute(select(Tenant))).scalars().all()
    return {t.slug: t for t in rows}


@pytest.mark.asyncio
async def test_multi_replica_auth_service_stateless_postgres_rls_and_redis(
    seeded_isolated_db: IsolatedTestDB,
) -> None:
    """Verify two auth-service replicas stay consistent across real Postgres RLS + Redis."""
    _, main_mod, settings_cls = _load_service("auth-service", "AuthServiceSettings")
    tenants = await _load_tenants(seeded_isolated_db)
    bistro = tenants["bistro-istanbul"]
    aegean = tenants["aegean-kitchen"]

    password = os.getenv("SEED_DEFAULT_PASSWORD", DEFAULT_DEMO_PASSWORD)
    shared_settings = settings_cls(
        _env_file=None,
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
        login_rate_limit_max_attempts=3,
        login_rate_limit_window_seconds=300,
    )

    eng1 = create_db_engine(seeded_isolated_db.app_url)
    eng2 = create_db_engine(seeded_isolated_db.app_url)
    sf1 = create_session_factory(eng1)
    sf2 = create_session_factory(eng2)
    redis1, redis2, is_real_redis = await _open_replica_redis_pair()

    redis_keys_to_clean: list[str] = []
    rate_ip = f"10.24.{uuid4().int % 200}.{uuid4().int % 200}"
    unique_waiter_email = f"day24-waiter-{uuid4().hex[:8]}@bistro.local"
    unique_waiter_pw = "TempDay24Pass!123"
    redis_keys_to_clean.append(f"login_fail:{rate_ip}:{bistro.slug}:{unique_waiter_email}")

    replica_1 = main_mod.create_app(
        shared_settings,
        redis_client=redis1,
        db_engine=eng1,
        db_session_factory=sf1,
    )
    replica_2 = main_mod.create_app(
        shared_settings,
        redis_client=redis2,
        db_engine=eng2,
        db_session_factory=sf2,
    )

    try:
        async with (
            AsyncClient(transport=ASGITransport(app=replica_1), base_url="http://auth-1") as c1,
            AsyncClient(transport=ASGITransport(app=replica_2), base_url="http://auth-2") as c2,
        ):
            # 1. Both replicas report ready against real PostgreSQL + Redis.
            for cli in (c1, c2):
                ready = await cli.get("/api/v1/auth/readyz")
                assert ready.status_code == 200, ready.text
                assert ready.json()["checks"] == {"postgres": True, "redis": True}

            # 2. Login on Replica 1 -> /me on Replica 2 succeeds.
            mgr_login = await c1.post(
                "/api/v1/auth/login",
                json={
                    "tenant_slug": bistro.slug,
                    "email": "manager@bistro.local",
                    "password": password,
                },
            )
            assert mgr_login.status_code == 200, mgr_login.text
            mgr_tok = mgr_login.json()["access_token"]
            mgr_refresh = mgr_login.json()["refresh_token"]
            mgr_hdrs = {"Authorization": f"Bearer {mgr_tok}"}
            redis_keys_to_clean.append(
                revoked_jti_key(
                    decode_jwt_token(mgr_refresh, expected_type="refresh", settings=shared_settings).jti  # noqa: E501
                )
            )

            me_r2 = await c2.get("/api/v1/auth/me", headers=mgr_hdrs)
            assert me_r2.status_code == 200, me_r2.text
            assert me_r2.json()["tenant_slug"] == bistro.slug

            # 3. Concurrent /refresh on Replica 1 & Replica 2 -> strictly one 200, one 401.
            ref1, ref2 = await asyncio.gather(
                c1.post("/api/v1/auth/refresh", json={"refresh_token": mgr_refresh}),
                c2.post("/api/v1/auth/refresh", json={"refresh_token": mgr_refresh}),
            )
            assert sorted([ref1.status_code, ref2.status_code]) == [200, 401]
            loser = ref1 if ref1.status_code == 401 else ref2
            assert loser.json()["detail"] == "Refresh token has been revoked."

            # 4. Manager creates waiter on Replica 1 -> waiter logs in on Replica 2 -> RLS check.
            created = await c1.post(
                "/api/v1/auth/users",
                headers=mgr_hdrs,
                json={
                    "full_name": "Day24 Multi Replica Waiter",
                    "email": unique_waiter_email,
                    "role": UserRole.WAITER.value,
                    "password": unique_waiter_pw,
                },
            )
            assert created.status_code == 201, created.text
            new_waiter_id = created.json()["id"]

            waiter_login = await c2.post(
                "/api/v1/auth/login",
                json={
                    "tenant_slug": bistro.slug,
                    "email": unique_waiter_email,
                    "password": unique_waiter_pw,
                },
                headers={"X-Real-IP": rate_ip},
            )
            assert waiter_login.status_code == 200, waiter_login.text
            w_access = waiter_login.json()["access_token"]
            w_refresh = waiter_login.json()["refresh_token"]
            redis_keys_to_clean.append(
                revoked_jti_key(
                    decode_jwt_token(w_access, expected_type="access", settings=shared_settings).jti
                )
            )
            redis_keys_to_clean.append(
                revoked_jti_key(
                    decode_jwt_token(w_refresh, expected_type="refresh", settings=shared_settings).jti  # noqa: E501
                )
            )

            aegean_login = await c2.post(
                "/api/v1/auth/login",
                json={
                    "tenant_slug": aegean.slug,
                    "email": "manager@aegean.local",
                    "password": password,
                },
            )
            assert aegean_login.status_code == 200, aegean_login.text
            aegean_hdrs = {"Authorization": f"Bearer {aegean_login.json()['access_token']}"}

            for cli in (c1, c2):
                aegean_users = await cli.get("/api/v1/auth/users", headers=aegean_hdrs)
                assert aegean_users.status_code == 200
                assert all(u["email"] != unique_waiter_email for u in aegean_users.json()["items"])

            # 5. Logout on Replica 1 immediately revokes access on Replica 2.
            logout_res = await c1.post(
                "/api/v1/auth/logout",
                headers={"Authorization": f"Bearer {w_access}"},
                json={"refresh_token": w_refresh},
            )
            assert logout_res.status_code == 204
            me_after_logout = await c2.get(
                "/api/v1/auth/me",
                headers={"Authorization": f"Bearer {w_access}"},
            )
            assert me_after_logout.status_code == 401
            assert me_after_logout.json()["detail"] == "Token has been revoked."

            # 6. KVKK anonymization on Replica 2 blocks subsequent login & /me on Replica 1.
            fresh_w = await c2.post(
                "/api/v1/auth/login",
                json={
                    "tenant_slug": bistro.slug,
                    "email": unique_waiter_email,
                    "password": unique_waiter_pw,
                },
                headers={"X-Real-IP": rate_ip},
            )
            assert fresh_w.status_code == 200
            fresh_w_hdrs = {"Authorization": f"Bearer {fresh_w.json()['access_token']}"}

            anon_res = await c2.delete(f"/api/v1/auth/users/{new_waiter_id}", headers=mgr_hdrs)
            assert anon_res.status_code == 200, anon_res.text

            blocked_me = await c1.get("/api/v1/auth/me", headers=fresh_w_hdrs)
            assert blocked_me.status_code == 401
            blocked_login = await c1.post(
                "/api/v1/auth/login",
                json={
                    "tenant_slug": bistro.slug,
                    "email": unique_waiter_email,
                    "password": unique_waiter_pw,
                },
                headers={"X-Real-IP": rate_ip},
            )
            assert blocked_login.status_code == 401

            # 7. Distributed failed-login rate limiting alternating Replica 1 and Replica 2.
            rl_email = f"day24-rl-{uuid4().hex[:8]}@bistro.local"
            rl_key = f"login_fail:{rate_ip}:{bistro.slug}:{rl_email}"
            redis_keys_to_clean.append(rl_key)
            bad = {"tenant_slug": bistro.slug, "email": rl_email, "password": "BadPassword!"}
            hdr = {"X-Real-IP": rate_ip}
            assert (await c1.post("/api/v1/auth/login", json=bad, headers=hdr)).status_code == 401
            assert (await c2.post("/api/v1/auth/login", json=bad, headers=hdr)).status_code == 401
            assert (await c1.post("/api/v1/auth/login", json=bad, headers=hdr)).status_code == 401
            assert (await c2.post("/api/v1/auth/login", json=bad, headers=hdr)).status_code == 429
    finally:
        if redis_keys_to_clean:
            await redis1.delete(*redis_keys_to_clean)
        await eng1.dispose()
        await eng2.dispose()
        if is_real_redis:
            await close_redis(redis1)
            await close_redis(redis2)


@pytest.mark.asyncio
async def test_multi_replica_menu_stock_service_stateless_redis_cache_and_postgres_rls(
    seeded_isolated_db: IsolatedTestDB,
) -> None:
    """Verify two menu-stock-service replicas share cache, RLS isolation, and atomic rotation."""
    _, main_mod, settings_cls = _load_service("menu-stock-service", "MenuStockServiceSettings")
    tenants = await _load_tenants(seeded_isolated_db)
    bistro = tenants["bistro-istanbul"]
    aegean = tenants["aegean-kitchen"]

    async with seeded_isolated_db.tenant_session(bistro.id) as session:
        bistro_table = (
            await session.execute(
                select(RestaurantTable).order_by(RestaurantTable.table_number.asc())
            )
        ).scalars().first()
        assert bistro_table is not None

    async with seeded_isolated_db.admin_session_factory() as session:
        bistro_manager = (
            await session.execute(
                select(User).where(User.tenant_id == bistro.id, User.role == UserRole.MANAGER)
            )
        ).scalar_one()
        bistro_waiter = (
            await session.execute(
                select(User).where(User.tenant_id == bistro.id, User.role == UserRole.WAITER)
            )
        ).scalar_one()
        aegean_manager = (
            await session.execute(
                select(User).where(User.tenant_id == aegean.id, User.role == UserRole.MANAGER)
            )
        ).scalar_one()

    shared_settings = settings_cls(
        _env_file=None,
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
        menu_cache_ttl_seconds=300,
    )

    eng1 = create_db_engine(seeded_isolated_db.app_url)
    eng2 = create_db_engine(seeded_isolated_db.app_url)
    sf1 = create_session_factory(eng1)
    sf2 = create_session_factory(eng2)
    redis1, redis2, is_real_redis = await _open_replica_redis_pair()

    bistro_cache = menu_cache_key(bistro.id)
    aegean_cache = menu_cache_key(aegean.id)
    redis_keys_to_clean = [bistro_cache, aegean_cache]

    replica_1 = main_mod.create_app(
        shared_settings,
        redis_client=redis1,
        db_engine=eng1,
        db_session_factory=sf1,
    )
    replica_2 = main_mod.create_app(
        shared_settings,
        redis_client=redis2,
        db_engine=eng2,
        db_session_factory=sf2,
    )

    mgr_a_hdrs = {
        "Authorization": (
            f"Bearer {create_access_token(user_id=bistro_manager.id, tenant_id=bistro.id, role=UserRole.MANAGER, settings=shared_settings)}"  # noqa: E501
        )
    }
    waiter_a_tok = create_access_token(
        user_id=bistro_waiter.id,
        tenant_id=bistro.id,
        role=UserRole.WAITER,
        settings=shared_settings,
    )
    waiter_a_hdrs = {"Authorization": f"Bearer {waiter_a_tok}"}
    mgr_b_hdrs = {
        "Authorization": (
            f"Bearer {create_access_token(user_id=aegean_manager.id, tenant_id=aegean.id, role=UserRole.MANAGER, settings=shared_settings)}"  # noqa: E501
        )
    }

    redis_keys_to_clean.append(
        revoked_jti_key(
            decode_jwt_token(waiter_a_tok, expected_type="access", settings=shared_settings).jti
        )
    )

    try:
        async with (
            AsyncClient(transport=ASGITransport(app=replica_1), base_url="http://menu-1") as c1,
            AsyncClient(transport=ASGITransport(app=replica_2), base_url="http://menu-2") as c2,
        ):
            # 1. Both replicas report ready against real PostgreSQL + Redis.
            for cli in (c1, c2):
                ready = await cli.get("/api/v1/menu/readyz")
                assert ready.status_code == 200, ready.text
                assert ready.json()["checks"] == {"postgres": True, "redis": True}

            # 2. Warm Tenant A on Replica 1 -> Replica 2 matches; Tenant B stays isolated.
            a1 = await c1.get("/api/v1/menu", headers=waiter_a_hdrs)
            assert a1.status_code == 200
            assert await redis2.exists(bistro_cache) == 1
            a2 = await c2.get("/api/v1/menu", headers=waiter_a_hdrs)
            assert a2.status_code == 200
            assert a2.json() == a1.json()

            b1 = await c1.get("/api/v1/menu", headers=mgr_b_hdrs)
            b2 = await c2.get("/api/v1/menu", headers=mgr_b_hdrs)
            assert b1.status_code == 200 and b2.status_code == 200
            assert b1.json() == b2.json()
            assert await redis1.exists(aegean_cache) == 1

            # 3. Create dish on Replica 1 -> evicts Bistro cache only; Replica 2 returns it.
            dish_name = f"Day24 Stateless Dish {uuid4().hex[:6]}"
            created = await c1.post(
                "/api/v1/menu",
                headers=mgr_a_hdrs,
                json={
                    "name": dish_name,
                    "category": "Main Course",
                    "price": "210.00",
                    "stock_qty": 5,
                    "is_available": True,
                },
            )
            assert created.status_code == 201, created.text
            dish_id = created.json()["id"]
            assert await redis2.exists(bistro_cache) == 0
            assert await redis2.exists(aegean_cache) == 1

            a2_after_create = await c2.get("/api/v1/menu", headers=waiter_a_hdrs)
            assert any(m["id"] == dish_id for m in a2_after_create.json()["items"])

            # 4. PATCH price on Replica 2 -> Replica 1 serves updated price immediately.
            patched = await c2.patch(
                f"/api/v1/menu/{dish_id}",
                headers=mgr_a_hdrs,
                json={"price": "249.50"},
            )
            assert patched.status_code == 200
            a1_after_patch = await c1.get("/api/v1/menu", headers=waiter_a_hdrs)
            assert next(m for m in a1_after_patch.json()["items"] if m["id"] == dish_id)["price"] == "249.50"  # noqa: E501

            # 5. PATCH stock -> 0 on Replica 1 -> Replica 2 reflects sold-out + RLS audit logs.
            stocked = await c1.patch(
                f"/api/v1/menu/{dish_id}/stock",
                headers=mgr_a_hdrs,
                json={"stock_qty": 0, "reason": "Day24 multi-replica check"},
            )
            assert stocked.status_code == 200
            a2_after_stock = await c2.get("/api/v1/menu", headers=waiter_a_hdrs)
            dish_row = next(m for m in a2_after_stock.json()["items"] if m["id"] == dish_id)
            assert dish_row["stock_qty"] == 0 and dish_row["is_sold_out"] is True

            bistro_audit = await c2.get(
                "/api/v1/audit-logs?action=STOCK_UPDATED",
                headers=mgr_a_hdrs,
            )
            assert bistro_audit.status_code == 200
            assert any(row["entity_id"] == dish_id for row in bistro_audit.json()["items"])

            aegean_audit = await c1.get(
                "/api/v1/audit-logs?action=STOCK_UPDATED",
                headers=mgr_b_hdrs,
            )
            assert aegean_audit.status_code == 200
            assert all(row["entity_id"] != dish_id for row in aegean_audit.json()["items"])

            # 6. Concurrent QR token rotations across replicas increment atomically.
            orig_qr_res = await c1.get(
                f"/api/v1/tables/{bistro_table.id}/qr-token",
                headers=mgr_a_hdrs,
            )
            assert orig_qr_res.status_code == 200
            orig_qr_token = orig_qr_res.json()["qr_token"]
            orig_version = orig_qr_res.json()["qr_version"]

            rot1, rot2 = await asyncio.gather(
                c1.post(f"/api/v1/tables/{bistro_table.id}/qr-token/rotate", headers=mgr_a_hdrs),
                c2.post(f"/api/v1/tables/{bistro_table.id}/qr-token/rotate", headers=mgr_a_hdrs),
            )
            assert rot1.status_code == 200 and rot2.status_code == 200
            versions = sorted([rot1.json()["qr_version"], rot2.json()["qr_version"]])
            assert versions == [orig_version + 1, orig_version + 2]

            latest_qr_res = await c1.get(
                f"/api/v1/tables/{bistro_table.id}/qr-token",
                headers=mgr_a_hdrs,
            )
            assert latest_qr_res.status_code == 200
            latest_qr_token = latest_qr_res.json()["qr_token"]
            assert latest_qr_res.json()["qr_version"] == orig_version + 2

            async with seeded_isolated_db.admin_session_factory() as verify_sess:
                async with verify_sess.begin():
                    verified = await verify_qr_table_access(
                        verify_sess, latest_qr_token, settings=shared_settings
                    )
                    assert verified.payload.qr_version == orig_version + 2

            async with seeded_isolated_db.admin_session_factory() as verify_old_sess:
                async with verify_old_sess.begin():
                    from fastapi import HTTPException

                    with pytest.raises(HTTPException) as exc_info:
                        await verify_qr_table_access(
                            verify_old_sess, orig_qr_token, settings=shared_settings
                        )
                    assert exc_info.value.status_code == 401

            # 7. Interleaved Tenant A / B calls confirm pooled connections never leak RLS context.
            interleaved_a = await c1.get("/api/v1/menu", headers=waiter_a_hdrs)
            interleaved_b = await c1.get("/api/v1/menu", headers=mgr_b_hdrs)
            assert any(m["id"] == dish_id for m in interleaved_a.json()["items"])
            assert all(m["id"] != dish_id for m in interleaved_b.json()["items"])

            # 8. Revoking waiter JTI in shared Redis blocks both replicas immediately.
            waiter_jti = decode_jwt_token(
                waiter_a_tok, expected_type="access", settings=shared_settings
            ).jti
            assert await claim_jti_revocation(redis1, waiter_jti, 300) is True
            assert (await c1.get("/api/v1/menu", headers=waiter_a_hdrs)).status_code == 401
            assert (await c2.get("/api/v1/menu", headers=waiter_a_hdrs)).status_code == 401
    finally:
        if redis_keys_to_clean:
            await redis1.delete(*redis_keys_to_clean)
        await eng1.dispose()
        await eng2.dispose()
        if is_real_redis:
            await close_redis(redis1)
            await close_redis(redis2)
