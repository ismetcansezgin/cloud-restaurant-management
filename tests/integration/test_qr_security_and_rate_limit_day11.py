"""Day 11 PostgreSQL RLS, QR token rotation/signature/expiry, and rate-limit integration tests."""

from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import jwt
import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis, IsolatedTestDB
from tests.integration.test_concurrent_stock_and_rls import load_service_modules

from shared.audit import AuditAction
from shared.models import AuditLog, MenuItem, RestaurantTable, Tenant, User, UserRole
from shared.qr_protection import (
    QR_INVALID_TOKEN_DETAIL,
    QR_RATE_LIMIT_DETAIL,
    verify_qr_table_access,
)
from shared.security import create_access_token, create_qr_token


def has_qr_order_routes(order_app: FastAPI) -> bool:
    """Return True once order-service mounts Customer QR `/menu` and `/orders` routes."""
    paths = order_app.openapi().get("paths", {})
    menu_ops = paths.get("/api/v1/qr/{token}/menu", {})
    orders_ops = paths.get("/api/v1/qr/{token}/orders", {})
    return (
        "get" in {method.lower() for method in menu_ops}
        and "post" in {method.lower() for method in orders_ops}
    )


def _auth_headers(
    *,
    user_id: UUID,
    tenant_id: UUID,
    role: UserRole,
    settings: Any,
) -> dict[str, str]:
    token = create_access_token(
        user_id=user_id,
        tenant_id=tenant_id,
        role=role,
        settings=settings,
    )
    return {"Authorization": f"Bearer {token}"}


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


@pytest.mark.asyncio
async def test_qr_token_issuance_rotation_signature_expiry_and_rls_in_postgres(
    seeded_isolated_db: IsolatedTestDB,
    fake_redis: InMemoryRedis,
) -> None:
    async with seeded_isolated_db.admin_session_factory() as admin_session:
        tenants = (await admin_session.execute(select(Tenant))).scalars().all()
        by_slug = {tenant.slug: tenant for tenant in tenants}
        bistro = by_slug["bistro-istanbul"]
        aegean = by_slug["aegean-kitchen"]

    async with seeded_isolated_db.tenant_session(bistro.id) as session_a:
        bistro_users = (await session_a.execute(select(User))).scalars().all()
        bistro_mgr = next(u for u in bistro_users if u.role == UserRole.MANAGER.value)
        bistro_table = (
            await session_a.execute(
                select(RestaurantTable).order_by(RestaurantTable.table_number.asc())
            )
        ).scalars().first()
        assert bistro_table is not None

    async with seeded_isolated_db.tenant_session(aegean.id) as session_b:
        aegean_users = (await session_b.execute(select(User))).scalars().all()
        aegean_mgr = next(u for u in aegean_users if u.role == UserRole.MANAGER.value)

    menu_settings_cls, create_menu_app = load_service_modules(
        "menu-stock-service",
        "MenuStockServiceSettings",
    )
    menu_settings = menu_settings_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    menu_app = create_menu_app(
        menu_settings,
        redis_client=fake_redis,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )

    bistro_mgr_headers = _auth_headers(
        user_id=bistro_mgr.id,
        tenant_id=bistro.id,
        role=UserRole.MANAGER,
        settings=menu_settings,
    )
    aegean_mgr_headers = _auth_headers(
        user_id=aegean_mgr.id,
        tenant_id=aegean.id,
        role=UserRole.MANAGER,
        settings=menu_settings,
    )

    transport = ASGITransport(app=menu_app)
    async with AsyncClient(transport=transport, base_url="http://menu-test") as menu_client:
        # Cross-tenant manager cannot fetch or rotate Bistro's table QR token.
        assert (
            await menu_client.get(
                f"/api/v1/tables/{bistro_table.id}/qr-token",
                headers=aegean_mgr_headers,
            )
        ).status_code == 404
        assert (
            await menu_client.post(
                f"/api/v1/tables/{bistro_table.id}/qr-token/rotate",
                headers=aegean_mgr_headers,
            )
        ).status_code == 404

        qr_resp = await menu_client.get(
            f"/api/v1/tables/{bistro_table.id}/qr-token",
            headers=bistro_mgr_headers,
        )
        assert qr_resp.status_code == 200, qr_resp.text
        qr_v1 = qr_resp.json()["qr_token"]

        # Valid QR token verifies cleanly under PostgreSQL `restaurant_app` RLS.
        async with seeded_isolated_db.app_session_factory() as verify_session:
            async with verify_session.begin():
                verified = await verify_qr_table_access(
                    verify_session,
                    qr_v1,
                    settings=menu_settings,
                )
                assert verified.payload.tenant_id == bistro.id
                assert verified.payload.table_id == bistro_table.id
                assert verified.payload.qr_version == bistro_table.qr_version

        # Expired, tampered, wrong-secret, alg=none, staff-JWT, and cross-tenant forged tokens fail.
        header_b64, payload_b64, sig_b64 = qr_v1.split(".")
        none_header = _b64url_encode(b'{"alg":"none","typ":"JWT"}')
        wrong_secret_qr = jwt.encode(
            {
                "typ": "table_qr",
                "tenant_id": str(bistro.id),
                "table_id": str(bistro_table.id),
                "table_number": bistro_table.table_number,
                "qr_version": bistro_table.qr_version,
                "iat": int(datetime.now(UTC).timestamp()),
                "exp": int((datetime.now(UTC) + timedelta(days=1)).timestamp()),
            },
            "wrong-qr-secret-key-at-least-32-bytes",
            algorithm="HS256",
        )
        forged_cross_tenant_qr = create_qr_token(
            tenant_id=aegean.id,
            table_id=bistro_table.id,
            table_number=bistro_table.table_number,
            qr_version=bistro_table.qr_version,
            settings=menu_settings,
        )
        expired_qr = create_qr_token(
            tenant_id=bistro.id,
            table_id=bistro_table.id,
            table_number=bistro_table.table_number,
            qr_version=bistro_table.qr_version,
            settings=menu_settings,
            expires_delta=timedelta(seconds=-30),
        )
        staff_jwt = create_access_token(
            user_id=bistro_mgr.id,
            tenant_id=bistro.id,
            role=UserRole.MANAGER,
            settings=menu_settings,
        )

        rejected_tokens = [
            expired_qr,
            f"{header_b64}.{payload_b64}.{sig_b64[:-1]}{'A' if sig_b64[-1] != 'A' else 'B'}",
            wrong_secret_qr,
            f"{none_header}.{payload_b64}.",
            staff_jwt,
            forged_cross_tenant_qr,
        ]
        for bad_token in rejected_tokens:
            async with seeded_isolated_db.app_session_factory() as verify_session:
                async with verify_session.begin():
                    with pytest.raises(HTTPException) as exc_info:
                        await verify_qr_table_access(
                            verify_session,
                            bad_token,
                            settings=menu_settings,
                        )
                    assert exc_info.value.status_code == 401
                    assert exc_info.value.detail == QR_INVALID_TOKEN_DETAIL

        # Rotate QR token: old v1 fails immediately, rotated v2 succeeds, audit log persisted.
        rotate_resp = await menu_client.post(
            f"/api/v1/tables/{bistro_table.id}/qr-token/rotate",
            headers=bistro_mgr_headers,
        )
        assert rotate_resp.status_code == 200, rotate_resp.text
        qr_v2 = rotate_resp.json()["qr_token"]
        assert rotate_resp.json()["qr_version"] == bistro_table.qr_version + 1

        async with seeded_isolated_db.app_session_factory() as verify_session:
            async with verify_session.begin():
                with pytest.raises(HTTPException) as stale_exc:
                    await verify_qr_table_access(
                        verify_session,
                        qr_v1,
                        settings=menu_settings,
                    )
                assert stale_exc.value.status_code == 401
                assert stale_exc.value.detail == QR_INVALID_TOKEN_DETAIL

        async with seeded_isolated_db.app_session_factory() as verify_session:
            async with verify_session.begin():
                verified_v2 = await verify_qr_table_access(
                    verify_session,
                    qr_v2,
                    settings=menu_settings,
                )
                assert verified_v2.payload.qr_version == bistro_table.qr_version + 1

    async with seeded_isolated_db.tenant_session(bistro.id) as audit_session:
        rotations = (
            await audit_session.execute(
                select(AuditLog).where(
                    AuditLog.entity_id == bistro_table.id,
                    AuditLog.action == AuditAction.QR_TOKEN_ROTATED.value,
                )
            )
        ).scalars().all()
        assert len(rotations) == 1
        assert rotations[0].user_id == bistro_mgr.id


@pytest.mark.asyncio
async def test_order_service_qr_rate_limit_and_live_qr_endpoints_if_mounted(
    seeded_isolated_db: IsolatedTestDB,
    fake_redis: InMemoryRedis,
) -> None:
    async with seeded_isolated_db.admin_session_factory() as admin_session:
        tenants = (await admin_session.execute(select(Tenant))).scalars().all()
        by_slug = {tenant.slug: tenant for tenant in tenants}
        bistro = by_slug["bistro-istanbul"]
        aegean = by_slug["aegean-kitchen"]

    async with seeded_isolated_db.tenant_session(bistro.id) as session_a:
        bistro_users = (await session_a.execute(select(User))).scalars().all()
        bistro_mgr = next(u for u in bistro_users if u.role == UserRole.MANAGER.value)
        bistro_table = (
            await session_a.execute(
                select(RestaurantTable).order_by(RestaurantTable.table_number.asc())
            )
        ).scalars().first()
        bistro_item = (
            await session_a.execute(
                select(MenuItem)
                .where(MenuItem.is_available.is_(True), MenuItem.stock_qty >= 5)
                .order_by(MenuItem.name.asc())
            )
        ).scalars().first()
        assert bistro_table is not None
        assert bistro_item is not None

    menu_settings_cls, create_menu_app = load_service_modules(
        "menu-stock-service",
        "MenuStockServiceSettings",
    )
    menu_settings = menu_settings_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    menu_app = create_menu_app(
        menu_settings,
        redis_client=fake_redis,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )

    order_settings_cls, create_order_app = load_service_modules(
        "order-service",
        "OrderServiceSettings",
    )
    order_settings = order_settings_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
        qr_max_token_length=512,
        qr_order_rate_limit_max_requests=2,
        qr_order_rate_limit_window_seconds=60,
        qr_read_rate_limit_max_requests=4,
        qr_read_rate_limit_window_seconds=60,
        qr_invalid_token_rate_limit_max_requests=3,
        qr_invalid_token_rate_limit_window_seconds=60,
    )
    order_app = create_order_app(
        order_settings,
        redis_client=fake_redis,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )

    bistro_mgr_headers = _auth_headers(
        user_id=bistro_mgr.id,
        tenant_id=bistro.id,
        role=UserRole.MANAGER,
        settings=menu_settings,
    )

    async with (
        AsyncClient(
            transport=ASGITransport(app=menu_app), base_url="http://menu-test"
        ) as menu_client,
        AsyncClient(
            transport=ASGITransport(app=order_app), base_url="http://order-test"
        ) as order_client,
    ):
        qr_resp = await menu_client.get(
            f"/api/v1/tables/{bistro_table.id}/qr-token",
            headers=bistro_mgr_headers,
        )
        assert qr_resp.status_code == 200
        qr_token = qr_resp.json()["qr_token"]

        # Oversized token rejected with 401 and counts toward invalid-token throttle (limit=3).
        oversized = "z" * 513
        probe_1 = await order_client.get(
            f"/api/v1/qr/{oversized}/menu",
            headers={"X-Real-IP": "198.51.100.88"},
        )
        assert probe_1.status_code == 401
        assert probe_1.json() == {"detail": QR_INVALID_TOKEN_DETAIL}

        for _ in range(2):
            await order_client.get(
                f"/api/v1/qr/{oversized}/menu",
                headers={"X-Real-IP": "198.51.100.88"},
            )
        throttled_probe = await order_client.get(
            f"/api/v1/qr/{oversized}/menu",
            headers={"X-Real-IP": "198.51.100.88"},
        )
        assert throttled_probe.status_code == 429
        assert throttled_probe.json() == {"detail": QR_RATE_LIMIT_DETAIL}
        assert int(throttled_probe.headers["Retry-After"]) >= 1

        # Per (IP, table_id) order rate limit enforced on order-service regardless of router mount.
        for _ in range(2):
            res = await order_client.post(
                f"/api/v1/qr/{qr_token}/orders",
                headers={
                    "X-Real-IP": "203.0.113.40",
                    "Idempotency-Key": str(uuid4()),
                },
                json={"items": [{"menu_item_id": str(bistro_item.id), "quantity": 1}]},
            )
            assert res.status_code in (201, 404)

        order_throttled = await order_client.post(
            f"/api/v1/qr/{qr_token}/orders",
            headers={
                "X-Real-IP": "203.0.113.40",
                "Idempotency-Key": str(uuid4()),
            },
            json={"items": [{"menu_item_id": str(bistro_item.id), "quantity": 1}]},
        )
        assert order_throttled.status_code == 429
        assert order_throttled.json() == {"detail": QR_RATE_LIMIT_DETAIL}
        assert int(order_throttled.headers["Retry-After"]) >= 1

        # Full live QR endpoint verification when Day 11 QR router is mounted on order-service.
        if has_qr_order_routes(order_app):
            menu_ok = await order_client.get(
                f"/api/v1/qr/{qr_token}/menu",
                headers={"X-Real-IP": "203.0.113.41"},
            )
            assert menu_ok.status_code == 200, menu_ok.text
            assert menu_ok.json()["table_id"] == str(bistro_table.id)

            expired_qr = create_qr_token(
                tenant_id=bistro.id,
                table_id=bistro_table.id,
                table_number=bistro_table.table_number,
                qr_version=bistro_table.qr_version,
                settings=order_settings,
                expires_delta=timedelta(seconds=-5),
            )
            forged_qr = create_qr_token(
                tenant_id=aegean.id,
                table_id=bistro_table.id,
                table_number=bistro_table.table_number,
                qr_version=bistro_table.qr_version,
                settings=order_settings,
            )
            for bad_qr in (expired_qr, f"{qr_token}x", forged_qr):
                bad_menu = await order_client.get(
                    f"/api/v1/qr/{bad_qr}/menu",
                    headers={"X-Real-IP": "203.0.113.42"},
                )
                assert bad_menu.status_code == 401
                assert bad_menu.json()["detail"] == QR_INVALID_TOKEN_DETAIL

            live_order = await order_client.post(
                f"/api/v1/qr/{qr_token}/orders",
                headers={
                    "X-Real-IP": "203.0.113.43",
                    "Idempotency-Key": str(uuid4()),
                },
                json={"items": [{"menu_item_id": str(bistro_item.id), "quantity": 1}]},
            )
            assert live_order.status_code == 201, live_order.text
            assert live_order.json()["source"] == "qr"

            # Rotate token and confirm old qr_token now returns 401 on live QR endpoints.
            rotate_res = await menu_client.post(
                f"/api/v1/tables/{bistro_table.id}/qr-token/rotate",
                headers=bistro_mgr_headers,
            )
            assert rotate_res.status_code == 200
            rotated_qr = rotate_res.json()["qr_token"]

            stale_menu = await order_client.get(
                f"/api/v1/qr/{qr_token}/menu",
                headers={"X-Real-IP": "203.0.113.44"},
            )
            assert stale_menu.status_code == 401
            assert (
                await order_client.get(
                    f"/api/v1/qr/{rotated_qr}/menu",
                    headers={"X-Real-IP": "203.0.113.44"},
                )
            ).status_code == 200


@pytest.mark.asyncio
async def test_live_tls_qr_token_rotation_and_abuse_protection(
    live_tls_base_url: str,
) -> None:
    async with httpx.AsyncClient(verify=False, timeout=15.0) as client:
        try:
            health = await client.get(f"{live_tls_base_url}/api/v1/orders/healthz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live Nginx gateway not reachable at {live_tls_base_url}: {exc}")
        assert health.status_code == 200

        login_resp = await client.post(
            f"{live_tls_base_url}/api/v1/auth/login",
            json={
                "tenant_slug": "bistro-istanbul",
                "email": "manager@bistro.local",
                "password": "DemoPass123!",
            },
        )
        assert login_resp.status_code == 200, login_resp.text
        mgr_headers = {"Authorization": f"Bearer {login_resp.json()['access_token']}"}

        tables_resp = await client.get(
            f"{live_tls_base_url}/api/v1/tables",
            headers=mgr_headers,
        )
        assert tables_resp.status_code == 200, tables_resp.text
        table_id = tables_resp.json()["items"][0]["id"]

        qr_resp = await client.get(
            f"{live_tls_base_url}/api/v1/tables/{table_id}/qr-token",
            headers=mgr_headers,
        )
        assert qr_resp.status_code == 200, qr_resp.text
        qr_token = qr_resp.json()["qr_token"]

        oversized_resp = await client.get(
            f"{live_tls_base_url}/api/v1/qr/{'x' * 2100}/menu",
        )
        assert oversized_resp.status_code == 401
        assert oversized_resp.json()["detail"] == QR_INVALID_TOKEN_DETAIL

        qr_menu_probe = await client.get(f"{live_tls_base_url}/api/v1/qr/{qr_token}/menu")
        if qr_menu_probe.status_code != 404:
            assert qr_menu_probe.status_code == 200
            rotate_resp = await client.post(
                f"{live_tls_base_url}/api/v1/tables/{table_id}/qr-token/rotate",
                headers=mgr_headers,
            )
            assert rotate_resp.status_code == 200, rotate_resp.text
            rotated_qr = rotate_resp.json()["qr_token"]

            assert (
                await client.get(f"{live_tls_base_url}/api/v1/qr/{qr_token}/menu")
            ).status_code == 401
            assert (
                await client.get(f"{live_tls_base_url}/api/v1/qr/{rotated_qr}/menu")
            ).status_code == 200
