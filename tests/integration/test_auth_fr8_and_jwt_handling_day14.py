"""Day 14 integration tests for FR-8 auth error messages and Frontend JWT handling.

Layer 1 (`seeded_isolated_db`):
    Exercises `auth-service`, `menu-stock-service`, `order-service`, and
    `billing-reports-service` against an isolated Alembic-migrated PostgreSQL 16
    database under `restaurant_app` (`NOSUPERUSER NOBYPASSRLS`) with RLS enforced.

Layer 2 (`live_tls_base_url`):
    Exercises the live Docker Compose Nginx TLS 1.3 gateway (`https://localhost`
    and `wss://localhost/ws`) for FR-8 login/refresh/Bearer/RBAC error payloads,
    CORS error headers, token rotation/revocation, KVKK deactivation invalidation,
    and expired/tampered/malformed JWT rejection.
"""

from __future__ import annotations

import asyncio
import os
import ssl
from datetime import timedelta
from urllib.parse import urlparse
from uuid import UUID, uuid4

import httpx
import pytest
import websockets
from httpx import ASGITransport, AsyncClient
from scripts.seed import DEFAULT_DEMO_PASSWORD
from sqlalchemy import select
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis, IsolatedTestDB
from tests.integration.test_concurrent_stock_and_rls import load_service_modules
from tests.integration.test_tenant_isolation import (
    build_alg_none_jwt,
    build_tampered_tenant_jwt,
)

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
from shared.security import TokenError, create_access_token, create_refresh_token, decode_jwt_token

EXPECTED_INVALID_LOGIN_DETAIL = "Invalid email, password, or restaurant code."
EXPECTED_RATE_LIMIT_DETAIL = "Too many failed login attempts. Please try again shortly."
EXPECTED_EXPIRED_REFRESH_DETAIL = "Refresh token has expired."
EXPECTED_INVALID_REFRESH_DETAIL = "Invalid refresh token."
EXPECTED_REVOKED_REFRESH_DETAIL = "Refresh token has been revoked."
EXPECTED_INACTIVE_SESSION_DETAIL = "User session is no longer active."


def _build_strict_tls13_ssl_context() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.maximum_version = ssl.TLSVersion.TLSv1_3
    return ctx


def _to_wss_base_url(live_tls_base_url: str) -> str:
    parsed = urlparse(live_tls_base_url)
    if parsed.scheme != "https" or not parsed.netloc:
        pytest.skip(f"LIVE_TLS_BASE_URL must be HTTPS, got {live_tls_base_url!r}")
    return f"wss://{parsed.netloc}"


async def _load_seeded_users(
    isolated_db: IsolatedTestDB,
) -> tuple[dict[str, Tenant], dict[str, User]]:
    async with isolated_db.admin_session_factory() as session:
        tenants = (await session.execute(select(Tenant))).scalars().all()
        users = (await session.execute(select(User))).scalars().all()
    return {t.slug: t for t in tenants}, {u.email: u for u in users}


@pytest.mark.asyncio
async def test_isolated_db_fr8_auth_errors_and_frontend_jwt_lifecycle(
    seeded_isolated_db: IsolatedTestDB,
) -> None:
    """Verify FR-8 error payloads and JWT refresh/revocation against PostgreSQL 16 + RLS."""
    tenants_by_slug, users_by_email = await _load_seeded_users(seeded_isolated_db)
    bistro = tenants_by_slug["bistro-istanbul"]
    bistro_waiter = users_by_email["waiter@bistro.local"]
    bistro_manager = users_by_email["manager@bistro.local"]

    redis = InMemoryRedis(healthy=True)
    auth_cfg, create_auth_app = load_service_modules("auth-service", "AuthServiceSettings")
    menu_cfg, create_menu_app = load_service_modules(
        "menu-stock-service", "MenuStockServiceSettings"
    )
    order_cfg, create_order_app = load_service_modules("order-service", "OrderServiceSettings")
    billing_cfg, create_billing_app = load_service_modules(
        "billing-reports-service", "BillingReportsServiceSettings"
    )

    auth_settings = auth_cfg(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
        login_rate_limit_max_attempts=3,
        login_rate_limit_window_seconds=120,
    )
    auth_app = create_auth_app(
        auth_settings,
        redis_client=redis,
        db_engine=seeded_isolated_db.app_engine,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )
    menu_app = create_menu_app(
        menu_cfg(jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET),
        redis_client=redis,
        db_engine=seeded_isolated_db.app_engine,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )
    order_app = create_order_app(
        order_cfg(jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET),
        redis_client=redis,
        db_engine=seeded_isolated_db.app_engine,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )
    billing_app = create_billing_app(
        billing_cfg(jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET),
        redis_client=redis,
        db_engine=seeded_isolated_db.app_engine,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )

    async with AsyncClient(transport=ASGITransport(app=auth_app), base_url="http://test") as client:
        # 1. Anti-enumeration login error parity across failure reasons
        for slug, email, password in (
            ("bistro-istanbul", "waiter@bistro.local", "WrongPassword!"),
            ("aegean-kitchen", "waiter@bistro.local", DEFAULT_DEMO_PASSWORD),
            ("bistro-istanbul", "nobody@bistro.local", DEFAULT_DEMO_PASSWORD),
            ("unknown-tenant", "waiter@bistro.local", DEFAULT_DEMO_PASSWORD),
        ):
            res = await client.post(
                "/api/v1/auth/login",
                json={"tenant_slug": slug, "email": email, "password": password},
            )
            assert res.status_code == 401
            assert res.json() == {"detail": EXPECTED_INVALID_LOGIN_DETAIL}

        # 2. Rate limiting after 3 failed attempts on an isolated synthetic email
        for _ in range(3):
            fail = await client.post(
                "/api/v1/auth/login",
                json={
                    "tenant_slug": "bistro-istanbul",
                    "email": "lockout-probe@bistro.local",
                    "password": "BadPassword!",
                },
            )
            assert fail.status_code == 401
        blocked = await client.post(
            "/api/v1/auth/login",
            json={
                "tenant_slug": "bistro-istanbul",
                "email": "lockout-probe@bistro.local",
                "password": DEFAULT_DEMO_PASSWORD,
            },
        )
        assert blocked.status_code == 429
        assert blocked.json() == {"detail": EXPECTED_RATE_LIMIT_DETAIL}

        # 3. Login -> expired access JWT -> /refresh rotation -> /me succeeds -> replay rejected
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

        expired_access = create_access_token(
            user_id=bistro_waiter.id,
            tenant_id=bistro.id,
            role=UserRole.WAITER,
            settings=auth_settings,
            expires_delta=timedelta(seconds=-30),
        )
        expired_me = await client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {expired_access}"},
        )
        assert expired_me.status_code == 401
        assert expired_me.json() == {"detail": EXPIRED_ACCESS_TOKEN_DETAIL}
        assert expired_me.headers.get("www-authenticate") == "Bearer"

        refresh_res = await client.post(
            "/api/v1/auth/refresh",
            json={"refresh_token": old_refresh},
        )
        assert refresh_res.status_code == 200
        rotated = refresh_res.json()

        retried_me = await client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {rotated['access_token']}"},
        )
        assert retried_me.status_code == 200
        assert retried_me.json()["email"] == "waiter@bistro.local"

        replay_res = await client.post(
            "/api/v1/auth/refresh",
            json={"refresh_token": old_refresh},
        )
        assert replay_res.status_code == 401
        assert replay_res.json() == {"detail": EXPECTED_REVOKED_REFRESH_DETAIL}

        # Expired & invalid refresh tokens return distinct FR-8 messages
        expired_refresh = create_refresh_token(
            user_id=bistro_waiter.id,
            tenant_id=bistro.id,
            role=UserRole.WAITER,
            settings=auth_settings,
            expires_delta=timedelta(seconds=-30),
        )
        exp_ref_res = await client.post(
            "/api/v1/auth/refresh",
            json={"refresh_token": expired_refresh},
        )
        assert exp_ref_res.status_code == 401
        assert exp_ref_res.json() == {"detail": EXPECTED_EXPIRED_REFRESH_DETAIL}

        bad_ref_res = await client.post(
            "/api/v1/auth/refresh",
            json={"refresh_token": "tampered.or.malformed"},
        )
        assert bad_ref_res.status_code == 401
        assert bad_ref_res.json() == {"detail": EXPECTED_INVALID_REFRESH_DETAIL}

        # 4. Logout revokes access & refresh tokens
        logout_res = await client.post(
            "/api/v1/auth/logout",
            headers={"Authorization": f"Bearer {rotated['access_token']}"},
            json={"refresh_token": rotated["refresh_token"]},
        )
        assert logout_res.status_code == 204
        revoked_me = await client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {rotated['access_token']}"},
        )
        assert revoked_me.status_code == 401
        assert revoked_me.json() == {"detail": REVOKED_TOKEN_DETAIL}

        # 5. KVKK deactivation invalidates /me, /refresh, and subsequent /login
        mgr_token = create_access_token(
            user_id=bistro_manager.id,
            tenant_id=bistro.id,
            role=UserRole.MANAGER,
            settings=auth_settings,
        )
        create_staff = await client.post(
            "/api/v1/auth/users",
            headers={"Authorization": f"Bearer {mgr_token}"},
            json={
                "full_name": "Day 14 Temp Staff",
                "email": "day14-temp@bistro.local",
                "role": "waiter",
                "password": "TempStaffPassword123!",
            },
        )
        assert create_staff.status_code == 201
        temp_id = UUID(create_staff.json()["id"])

        temp_login = await client.post(
            "/api/v1/auth/login",
            json={
                "tenant_slug": "bistro-istanbul",
                "email": "day14-temp@bistro.local",
                "password": "TempStaffPassword123!",
            },
        )
        assert temp_login.status_code == 200
        temp_tokens = temp_login.json()

        anon_res = await client.delete(
            f"/api/v1/auth/users/{temp_id}",
            headers={"Authorization": f"Bearer {mgr_token}"},
        )
        assert anon_res.status_code == 200

        inactive_me = await client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {temp_tokens['access_token']}"},
        )
        assert inactive_me.status_code == 401
        assert inactive_me.json() == {"detail": REVOKED_TOKEN_DETAIL}

        inactive_refresh = await client.post(
            "/api/v1/auth/refresh",
            json={"refresh_token": temp_tokens["refresh_token"]},
        )
        assert inactive_refresh.status_code == 401
        assert inactive_refresh.json() == {"detail": EXPECTED_REVOKED_REFRESH_DETAIL}

        inactive_login = await client.post(
            "/api/v1/auth/login",
            json={
                "tenant_slug": "bistro-istanbul",
                "email": "day14-temp@bistro.local",
                "password": "TempStaffPassword123!",
            },
        )
        assert inactive_login.status_code == 401
        assert inactive_login.json() == {"detail": EXPECTED_INVALID_LOGIN_DETAIL}

        # 6. Manager-only 403 check
        waiter_token = create_access_token(
            user_id=bistro_waiter.id,
            tenant_id=bistro.id,
            role=UserRole.WAITER,
            settings=auth_settings,
        )
        forbidden_users = await client.get(
            "/api/v1/auth/users",
            headers={"Authorization": f"Bearer {waiter_token}"},
        )
        assert forbidden_users.status_code == 403
        assert forbidden_users.json() == {"detail": MANAGER_ONLY_DETAIL}

    # 7. Cross-service Bearer 401 consistency across menu, order, and billing services
    for svc_app, path in (
        (menu_app, "/api/v1/menu"),
        (order_app, "/api/v1/orders/kds"),
        (billing_app, "/api/v1/bills/active"),
    ):
        async with AsyncClient(transport=ASGITransport(app=svc_app), base_url="http://test") as c:
            missing_res = await c.get(path)
            assert missing_res.status_code == 401
            assert missing_res.json() == {"detail": MISSING_BEARER_DETAIL}

            alg_none_header = f"Bearer {build_alg_none_jwt(bistro_waiter.id, bistro.id)}"
            bad_res = await c.get(
                path,
                headers={"Authorization": alg_none_header},
            )
            assert bad_res.status_code == 401
            assert bad_res.json() == {"detail": INVALID_TOKEN_DETAIL}

    async with AsyncClient(transport=ASGITransport(app=billing_app), base_url="http://test") as c:
        mgr_tok = create_access_token(
            user_id=bistro_manager.id,
            tenant_id=bistro.id,
            role=UserRole.MANAGER,
            settings=auth_settings,
        )
        close_forbidden = await c.post(
            "/api/v1/bills/close",
            headers={"Authorization": f"Bearer {mgr_tok}"},
            json={"table_id": str(uuid4()), "payment_method": "cash"},
        )
        assert close_forbidden.status_code == 403
        assert close_forbidden.json() == {"detail": CASHIER_ONLY_DETAIL}


@pytest.mark.asyncio
async def test_live_tls_fr8_auth_errors_and_jwt_lifecycle(live_tls_base_url: str) -> None:
    """Verify FR-8 auth errors, JWT rotation/expiry/revocation, and WSS auth over Nginx TLS 1.3."""
    api_base = f"{live_tls_base_url}/api/v1"
    wss_base = _to_wss_base_url(live_tls_base_url)
    ssl_ctx = _build_strict_tls13_ssl_context()
    password = os.getenv("SEED_DEFAULT_PASSWORD", DEFAULT_DEMO_PASSWORD)

    async with httpx.AsyncClient(verify=False, timeout=15.0) as client:
        try:
            auth_ready = await client.get(f"{api_base}/auth/readyz")
            ws_ready = await client.get(f"{live_tls_base_url}/ws/readyz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live Nginx TLS stack unreachable at {live_tls_base_url}: {exc}")
        if auth_ready.status_code != 200 or ws_ready.status_code != 200:
            pytest.skip("Live auth-service or realtime-gateway is not ready.")

        # Log in as seeded Bistro manager to create an isolated temporary staff user
        mgr_login = await client.post(
            f"{api_base}/auth/login",
            json={
                "tenant_slug": "bistro-istanbul",
                "email": "manager@bistro.local",
                "password": password,
            },
        )
        assert mgr_login.status_code == 200
        mgr_token = mgr_login.json()["access_token"]

        suffix = uuid4().hex[:8]
        temp_email = f"day14-live-{suffix}@bistro.local"
        temp_password = f"LiveDay14!{suffix}"
        create_res = await client.post(
            f"{api_base}/auth/users",
            headers={"Authorization": f"Bearer {mgr_token}"},
            json={
                "full_name": "Day 14 Live Probe",
                "email": temp_email,
                "role": "waiter",
                "password": temp_password,
            },
        )
        assert create_res.status_code == 201
        temp_user_id = create_res.json()["id"]

        # 1. Anti-enumeration login error parity + CORS header
        for slug, email, pw in (
            ("bistro-istanbul", temp_email, "WrongPassword!"),
            ("aegean-kitchen", temp_email, temp_password),
            ("bistro-istanbul", f"missing-{suffix}@bistro.local", password),
            (f"unknown-slug-{suffix}", temp_email, password),
        ):
            fail_res = await client.post(
                f"{api_base}/auth/login",
                headers={"Origin": "https://localhost"},
                json={"tenant_slug": slug, "email": email, "password": pw},
            )
            assert fail_res.status_code == 401
            assert fail_res.json() == {"detail": EXPECTED_INVALID_LOGIN_DETAIL}
            assert fail_res.headers.get("access-control-allow-origin") == "https://localhost"

        # 2. Successful login -> /me -> /refresh rotation -> replay 401 -> WSS connect -> /logout
        login_res = await client.post(
            f"{api_base}/auth/login",
            json={"tenant_slug": "bistro-istanbul", "email": temp_email, "password": temp_password},
        )
        assert login_res.status_code == 200
        login_body = login_res.json()
        access_1 = login_body["access_token"]
        refresh_1 = login_body["refresh_token"]
        tenant_id = login_body["user"]["tenant_id"]

        refresh_res = await client.post(
            f"{api_base}/auth/refresh",
            json={"refresh_token": refresh_1},
        )
        assert refresh_res.status_code == 200
        rotated = refresh_res.json()
        access_2 = rotated["access_token"]
        refresh_2 = rotated["refresh_token"]

        replay_res = await client.post(
            f"{api_base}/auth/refresh",
            json={"refresh_token": refresh_1},
        )
        assert replay_res.status_code == 401
        assert replay_res.json() == {"detail": EXPECTED_REVOKED_REFRESH_DETAIL}

        # Rotated access token works on REST /me and WSS /ws
        me_res = await client.get(
            f"{api_base}/auth/me",
            headers={"Authorization": f"Bearer {access_2}"},
        )
        assert me_res.status_code == 200
        assert me_res.json()["email"] == temp_email

        async with websockets.connect(
            f"{wss_base}/ws?token={access_2}&channels=tables,kds",
            ssl=ssl_ctx,
            open_timeout=10,
            ping_interval=None,
        ) as ws:
            hello = await asyncio.wait_for(ws.recv(), timeout=5.0)
            assert f'"tenant_id":"{tenant_id}"' in hello.replace(" ", "")

        # Logout revokes access_2 and refresh_2 across REST & WSS
        logout_res = await client.post(
            f"{api_base}/auth/logout",
            headers={"Authorization": f"Bearer {access_2}"},
            json={"refresh_token": refresh_2},
        )
        assert logout_res.status_code == 204

        revoked_me = await client.get(
            f"{api_base}/auth/me",
            headers={"Authorization": f"Bearer {access_2}", "Origin": "https://localhost"},
        )
        assert revoked_me.status_code == 401
        assert revoked_me.json() == {"detail": REVOKED_TOKEN_DETAIL}
        assert revoked_me.headers.get("access-control-allow-origin") == "https://localhost"

        revoked_refresh = await client.post(
            f"{api_base}/auth/refresh",
            json={"refresh_token": refresh_2},
        )
        assert revoked_refresh.status_code == 401
        assert revoked_refresh.json() == {"detail": EXPECTED_REVOKED_REFRESH_DETAIL}

        with pytest.raises(websockets.exceptions.WebSocketException) as ws_revoked_exc:
            async with websockets.connect(
                f"{wss_base}/ws?token={access_2}&channels=tables,kds",
                ssl=ssl_ctx,
                open_timeout=10,
                ping_interval=None,
            ) as revoked_ws:
                await asyncio.wait_for(revoked_ws.recv(), timeout=5.0)
        if isinstance(ws_revoked_exc.value, websockets.exceptions.ConnectionClosed):
            assert ws_revoked_exc.value.rcvd is not None
            assert ws_revoked_exc.value.rcvd.code == 4401

        # 3. Cross-service missing/malformed/tampered/alg=none Bearer checks
        tampered_tok = build_tampered_tenant_jwt(access_1, uuid4())
        alg_none_tok = build_alg_none_jwt(UUID(temp_user_id), UUID(tenant_id), role="waiter")
        for protected_path in (
            "/auth/me",
            "/menu",
            "/orders/kds",
            "/bills/active",
        ):
            missing = await client.get(f"{api_base}{protected_path}")
            assert missing.status_code == 401
            assert missing.json() == {"detail": MISSING_BEARER_DETAIL}

            for bad_tok in ("not.a.jwt", tampered_tok, alg_none_tok):
                invalid = await client.get(
                    f"{api_base}{protected_path}",
                    headers={"Authorization": f"Bearer {bad_tok}"},
                )
                assert invalid.status_code == 401
                assert invalid.json() == {"detail": INVALID_TOKEN_DETAIL}

        # 4. If local settings secret matches live stack signing secret, test expired JWTs live
        live_settings = BaseServiceSettings()
        try:
            decode_jwt_token(access_1, expected_type="access", settings=live_settings)
        except TokenError:
            live_settings = None

        if live_settings is not None:
            exp_access = create_access_token(
                user_id=UUID(temp_user_id),
                tenant_id=UUID(tenant_id),
                role=UserRole.WAITER,
                settings=live_settings,
                expires_delta=timedelta(seconds=-30),
            )
            exp_refresh = create_refresh_token(
                user_id=UUID(temp_user_id),
                tenant_id=UUID(tenant_id),
                role=UserRole.WAITER,
                settings=live_settings,
                expires_delta=timedelta(seconds=-30),
            )
            exp_me = await client.get(
                f"{api_base}/auth/me",
                headers={"Authorization": f"Bearer {exp_access}"},
            )
            assert exp_me.status_code == 401
            assert exp_me.json() == {"detail": EXPIRED_ACCESS_TOKEN_DETAIL}
            assert exp_me.headers.get("www-authenticate") == "Bearer"

            exp_ref = await client.post(
                f"{api_base}/auth/refresh",
                json={"refresh_token": exp_refresh},
            )
            assert exp_ref.status_code == 401
            assert exp_ref.json() == {"detail": EXPECTED_EXPIRED_REFRESH_DETAIL}
            assert exp_ref.headers.get("www-authenticate") == "Bearer"

        # 5. Log in again as temp user, anonymize via Manager (KVKK), and verify 401 invalidation
        login_2 = await client.post(
            f"{api_base}/auth/login",
            json={"tenant_slug": "bistro-istanbul", "email": temp_email, "password": temp_password},
        )
        assert login_2.status_code == 200
        temp_tokens_2 = login_2.json()

        anon_res = await client.delete(
            f"{api_base}/auth/users/{temp_user_id}",
            headers={"Authorization": f"Bearer {mgr_token}"},
        )
        assert anon_res.status_code == 200

        deactivated_me = await client.get(
            f"{api_base}/auth/me",
            headers={"Authorization": f"Bearer {temp_tokens_2['access_token']}"},
        )
        assert deactivated_me.status_code == 401
        assert deactivated_me.json() == {"detail": REVOKED_TOKEN_DETAIL}

        deactivated_ref = await client.post(
            f"{api_base}/auth/refresh",
            json={"refresh_token": temp_tokens_2["refresh_token"]},
        )
        assert deactivated_ref.status_code == 401
        assert deactivated_ref.json() == {"detail": EXPECTED_REVOKED_REFRESH_DETAIL}

        # Clean up manager probe token
        await client.post(
            f"{api_base}/auth/logout",
            headers={"Authorization": f"Bearer {mgr_token}"},
            json={"refresh_token": mgr_login.json()["refresh_token"]},
        )
