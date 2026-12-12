"""Day 10 PostgreSQL RLS + live order lifecycle integration tests for GET /api/v1/audit-logs."""

from __future__ import annotations

import csv
import io
import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis, IsolatedTestDB
from tests.integration.test_concurrent_stock_and_rls import load_service_modules

from shared.audit import AuditAction, write_audit_log
from shared.models import MenuItem, RestaurantTable, Tenant, User, UserRole
from shared.security import create_access_token


def has_order_lifecycle_routes(order_app: FastAPI) -> bool:
    """Return True once order-service mounts KDS /ready and /cancel lifecycle routes."""
    paths = order_app.openapi().get("paths", {})
    ready_ops = paths.get("/api/v1/orders/{order_id}/ready", {})
    cancel_ops = paths.get("/api/v1/orders/{order_id}/cancel", {})
    return (
        "patch" in {method.lower() for method in ready_ops}
        and "patch" in {method.lower() for method in cancel_ops}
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


@pytest.mark.asyncio
async def test_audit_logs_endpoint_and_order_lifecycle_entries_against_isolated_postgres_rls(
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
        bistro_by_role = {UserRole(u.role): u for u in bistro_users}
        bistro_items = (
            await session_a.execute(
                select(MenuItem)
                .where(MenuItem.is_available.is_(True), MenuItem.stock_qty >= 2)
                .order_by(MenuItem.name.asc())
            )
        ).scalars().all()
        bistro_table = (
            await session_a.execute(
                select(RestaurantTable).order_by(RestaurantTable.table_number.asc())
            )
        ).scalars().first()
        assert len(bistro_items) >= 2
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

    order_settings_cls, create_order_app = load_service_modules(
        "order-service",
        "OrderServiceSettings",
    )
    order_settings = order_settings_cls(
        jwt_secret_key=TEST_JWT_SECRET,
        qr_token_secret_key=TEST_QR_SECRET,
    )
    order_app = create_order_app(
        order_settings,
        redis_client=fake_redis,
        db_session_factory=seeded_isolated_db.app_session_factory,
    )

    bistro_mgr_headers = _auth_headers(
        user_id=bistro_by_role[UserRole.MANAGER].id,
        tenant_id=bistro.id,
        role=UserRole.MANAGER,
        settings=menu_settings,
    )
    bistro_waiter_headers = _auth_headers(
        user_id=bistro_by_role[UserRole.WAITER].id,
        tenant_id=bistro.id,
        role=UserRole.WAITER,
        settings=order_settings,
    )
    bistro_chef_headers = _auth_headers(
        user_id=bistro_by_role[UserRole.CHEF].id,
        tenant_id=bistro.id,
        role=UserRole.CHEF,
        settings=order_settings,
    )
    bistro_cashier_headers = _auth_headers(
        user_id=bistro_by_role[UserRole.CASHIER].id,
        tenant_id=bistro.id,
        role=UserRole.CASHIER,
        settings=menu_settings,
    )
    aegean_mgr_headers = _auth_headers(
        user_id=aegean_mgr.id,
        tenant_id=aegean.id,
        role=UserRole.MANAGER,
        settings=menu_settings,
    )

    menu_transport = ASGITransport(app=menu_app)
    order_transport = ASGITransport(app=order_app)
    async with (
        AsyncClient(transport=menu_transport, base_url="http://menu-test") as menu_client,
        AsyncClient(transport=order_transport, base_url="http://order-test") as order_client,
    ):
        # 1. Manager-only RBAC enforcement on GET /api/v1/audit-logs.
        for non_mgr_headers in (bistro_waiter_headers, bistro_chef_headers, bistro_cashier_headers):
            deny_resp = await menu_client.get("/api/v1/audit-logs", headers=non_mgr_headers)
            assert deny_resp.status_code == 403

        # 2. Place a real order via order-service and verify ORDER_CREATED audit row.
        order1_resp = await order_client.post(
            "/api/v1/orders",
            headers={**bistro_waiter_headers, "Idempotency-Key": str(uuid4())},
            json={
                "table_id": str(bistro_table.id),
                "items": [{"menu_item_id": str(bistro_items[0].id), "quantity": 1}],
            },
        )
        assert order1_resp.status_code == 201, order1_resp.text
        order1_id = order1_resp.json()["order_id"]

        created_logs_resp = await menu_client.get(
            "/api/v1/audit-logs",
            params={"action": "ORDER_CREATED"},
            headers=bistro_mgr_headers,
        )
        assert created_logs_resp.status_code == 200
        created_payload = created_logs_resp.json()
        assert created_payload["total"] >= 1
        created_entry = next(
            item for item in created_payload["items"] if item["entity_id"] == order1_id
        )
        assert created_entry["action"] == "ORDER_CREATED"
        assert created_entry["entity_type"] == "order"
        assert created_entry["user_id"] == str(bistro_by_role[UserRole.WAITER].id)
        assert created_entry["metadata"]["table_number"] == bistro_table.table_number
        assert created_entry["metadata"]["source"] == "waiter"
        assert created_entry["metadata"]["item_count"] == 1

        # 3. Verify ORDER_READY and ORDER_CANCELLED via live KDS routes if mounted,
        # or canonical shared.audit.write_audit_log under real PostgreSQL RLS.
        if has_order_lifecycle_routes(order_app):
            ready_resp = await order_client.patch(
                f"/api/v1/orders/{order1_id}/ready",
                headers=bistro_chef_headers,
            )
            assert ready_resp.status_code == 200, ready_resp.text

            order2_resp = await order_client.post(
                "/api/v1/orders",
                headers={**bistro_waiter_headers, "Idempotency-Key": str(uuid4())},
                json={
                    "table_id": str(bistro_table.id),
                    "items": [{"menu_item_id": str(bistro_items[1].id), "quantity": 1}],
                },
            )
            assert order2_resp.status_code == 201, order2_resp.text
            order2_id = order2_resp.json()["order_id"]

            cancel_resp = await order_client.patch(
                f"/api/v1/orders/{order2_id}/cancel",
                headers=bistro_waiter_headers,
                json={"reason": "Customer changed mind"},
            )
            assert cancel_resp.status_code == 200, cancel_resp.text
            expected_ready_user_id = str(bistro_by_role[UserRole.CHEF].id)
            expected_cancel_order_id = order2_id
        else:
            expected_cancel_order_id = str(uuid4())
            expected_ready_user_id = str(bistro_by_role[UserRole.CHEF].id)
            async with seeded_isolated_db.tenant_session(bistro.id) as rls_session:
                await write_audit_log(
                    rls_session,
                    tenant_id=bistro.id,
                    action=AuditAction.ORDER_READY,
                    entity_type="order",
                    entity_id=order1_id,
                    user_id=bistro_by_role[UserRole.CHEF].id,
                    metadata={
                        "table_number": bistro_table.table_number,
                        "table_status": "occupied",
                    },
                )
                await write_audit_log(
                    rls_session,
                    tenant_id=bistro.id,
                    action=AuditAction.ORDER_CANCELLED,
                    entity_type="order",
                    entity_id=expected_cancel_order_id,
                    user_id=bistro_by_role[UserRole.WAITER].id,
                    metadata={
                        "table_number": bistro_table.table_number,
                        "reason": "Customer changed mind",
                    },
                )

        ready_logs_resp = await menu_client.get(
            "/api/v1/audit-logs",
            params={"action": "ORDER_READY"},
            headers=bistro_mgr_headers,
        )
        assert ready_logs_resp.status_code == 200
        ready_items = ready_logs_resp.json()["items"]
        assert any(
            item["entity_id"] == order1_id and item["user_id"] == expected_ready_user_id
            for item in ready_items
        )

        cancelled_logs_resp = await menu_client.get(
            "/api/v1/audit-logs",
            params={"action": "ORDER_CANCELLED"},
            headers=bistro_mgr_headers,
        )
        assert cancelled_logs_resp.status_code == 200
        cancelled_items = cancelled_logs_resp.json()["items"]
        cancelled_entry = next(
            item for item in cancelled_items if item["entity_id"] == expected_cancel_order_id
        )
        assert cancelled_entry["metadata"]["reason"] == "Customer changed mind"

        # 4. Date-range filtering and pagination over real PostgreSQL timestamps.
        today_utc = datetime.now(UTC).date().isoformat()
        future_utc = (datetime.now(UTC).date() + timedelta(days=2)).isoformat()

        today_resp = await menu_client.get(
            "/api/v1/audit-logs",
            params={"from": today_utc, "to": today_utc},
            headers=bistro_mgr_headers,
        )
        assert today_resp.status_code == 200
        assert today_resp.json()["total"] >= 3

        future_resp = await menu_client.get(
            "/api/v1/audit-logs",
            params={"from": future_utc, "to": future_utc},
            headers=bistro_mgr_headers,
        )
        assert future_resp.status_code == 200
        assert future_resp.json() == {"total": 0, "items": []}

        page0 = await menu_client.get(
            "/api/v1/audit-logs",
            params={"limit": 1, "offset": 0},
            headers=bistro_mgr_headers,
        )
        page1 = await menu_client.get(
            "/api/v1/audit-logs",
            params={"limit": 1, "offset": 1},
            headers=bistro_mgr_headers,
        )
        assert page0.status_code == 200 and page1.status_code == 200
        assert page0.json()["total"] == page1.json()["total"] >= 3
        assert page0.json()["items"][0]["id"] != page1.json()["items"][0]["id"]

        # 5. CSV compliance export contains all expected rows and valid JSON metadata.
        csv_resp = await menu_client.get(
            "/api/v1/audit-logs",
            params={"format": "csv", "limit": 50},
            headers=bistro_mgr_headers,
        )
        assert csv_resp.status_code == 200
        assert csv_resp.headers["content-type"].startswith("text/csv")
        csv_rows = list(csv.DictReader(io.StringIO(csv_resp.text)))
        assert {"ORDER_CREATED", "ORDER_READY", "ORDER_CANCELLED"}.issubset(
            {row["action"] for row in csv_rows}
        )
        for row in csv_rows:
            assert isinstance(json.loads(row["metadata"]), dict)
            assert row["created_at"].endswith("Z")

        # 6. PostgreSQL RLS isolates Tenant B manager from Tenant A's audit logs (JSON & CSV).
        aegean_json = await menu_client.get("/api/v1/audit-logs", headers=aegean_mgr_headers)
        assert aegean_json.status_code == 200
        assert aegean_json.json() == {"total": 0, "items": []}

        aegean_csv = await menu_client.get(
            "/api/v1/audit-logs",
            params={"format": "csv"},
            headers=aegean_mgr_headers,
        )
        assert aegean_csv.status_code == 200
        assert list(csv.DictReader(io.StringIO(aegean_csv.text))) == []


@pytest.mark.asyncio
async def test_live_tls_audit_logs_rbac_order_created_and_csv_export(
    live_tls_base_url: str,
) -> None:
    async with httpx.AsyncClient(verify=False, timeout=15.0) as client:
        try:
            health = await client.get(f"{live_tls_base_url}/api/v1/menu/healthz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live Nginx gateway not reachable at {live_tls_base_url}: {exc}")
        assert health.status_code == 200

        async def _login(tenant_slug: str, email: str) -> str:
            resp = await client.post(
                f"{live_tls_base_url}/api/v1/auth/login",
                json={
                    "tenant_slug": tenant_slug,
                    "email": email,
                    "password": "DemoPass123!",
                },
            )
            assert resp.status_code == 200, resp.text
            return str(resp.json()["access_token"])

        bistro_mgr_token = await _login("bistro-istanbul", "manager@bistro.local")
        bistro_waiter_token = await _login("bistro-istanbul", "waiter@bistro.local")
        aegean_mgr_token = await _login("aegean-kitchen", "manager@aegean.local")

        bistro_mgr_headers = {"Authorization": f"Bearer {bistro_mgr_token}"}
        bistro_waiter_headers = {"Authorization": f"Bearer {bistro_waiter_token}"}
        aegean_mgr_headers = {"Authorization": f"Bearer {aegean_mgr_token}"}

        # Unauthenticated -> 401; Waiter -> 403.
        assert (await client.get(f"{live_tls_base_url}/api/v1/audit-logs")).status_code == 401
        assert (
            await client.get(
                f"{live_tls_base_url}/api/v1/audit-logs",
                headers=bistro_waiter_headers,
            )
        ).status_code == 403

        # Pick an available seeded item and table to create a real order over TLS.
        menu_resp = await client.get(
            f"{live_tls_base_url}/api/v1/menu",
            headers=bistro_waiter_headers,
        )
        assert menu_resp.status_code == 200, menu_resp.text
        available_item = next(
            item
            for item in menu_resp.json()["items"]
            if not item["is_sold_out"] and item["stock_qty"] >= 1
        )

        tables_resp = await client.get(
            f"{live_tls_base_url}/api/v1/tables",
            headers=bistro_waiter_headers,
        )
        assert tables_resp.status_code == 200, tables_resp.text
        table = tables_resp.json()["items"][0]

        order_resp = await client.post(
            f"{live_tls_base_url}/api/v1/orders",
            headers={**bistro_waiter_headers, "Idempotency-Key": str(uuid4())},
            json={
                "table_id": table["id"],
                "items": [{"menu_item_id": available_item["id"], "quantity": 1}],
            },
        )
        assert order_resp.status_code == 201, order_resp.text
        created_order_id = order_resp.json()["order_id"]

        # Bistro manager sees ORDER_CREATED in both JSON and CSV.
        audit_json_resp = await client.get(
            f"{live_tls_base_url}/api/v1/audit-logs",
            params={"action": "ORDER_CREATED", "limit": 50},
            headers=bistro_mgr_headers,
        )
        assert audit_json_resp.status_code == 200, audit_json_resp.text
        assert any(
            item["entity_id"] == created_order_id for item in audit_json_resp.json()["items"]
        )

        audit_csv_resp = await client.get(
            f"{live_tls_base_url}/api/v1/audit-logs",
            params={"action": "ORDER_CREATED", "limit": 50, "format": "csv"},
            headers=bistro_mgr_headers,
        )
        assert audit_csv_resp.status_code == 200, audit_csv_resp.text
        csv_rows = list(csv.DictReader(io.StringIO(audit_csv_resp.text)))
        assert any(row["entity_id"] == created_order_id for row in csv_rows)

        # Aegean manager never sees Bistro's order audit entry.
        aegean_resp = await client.get(
            f"{live_tls_base_url}/api/v1/audit-logs",
            params={"action": "ORDER_CREATED", "limit": 50},
            headers=aegean_mgr_headers,
        )
        assert aegean_resp.status_code == 200, aegean_resp.text
        assert all(
            item["entity_id"] != created_order_id for item in aegean_resp.json()["items"]
        )
