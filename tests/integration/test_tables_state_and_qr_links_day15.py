"""Day 15 integration tests for GET /api/v1/tables clean state & per-table QR links.

Layer 1 (`seeded_isolated_db`):
    Exercises `menu-stock-service`, `order-service`, and `billing-reports-service`
    against an isolated Alembic-migrated PostgreSQL 16 database under the
    least-privilege `restaurant_app` (`NOSUPERUSER NOBYPASSRLS`) role. Confirms
    `GET /api/v1/tables` returns clean FR-5 states and working per-table QR links
    across the full QR-order -> KDS-ready -> Cashier-close-bill -> QR-rotation
    lifecycle.

Layer 2 (`live_tls_base_url`):
    Non-destructive verification against the live Docker Compose Nginx TLS 1.3
    gateway (`https://localhost`) confirming RBAC, `Cache-Control: no-store`,
    tenant isolation, and live `/api/v1/qr/{token}/menu` resolution for table
    `qr_path` links.
"""

from __future__ import annotations

import os
from uuid import UUID, uuid4

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from scripts.seed import DEFAULT_DEMO_PASSWORD
from sqlalchemy import select
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis, IsolatedTestDB
from tests.integration.test_concurrent_stock_and_rls import load_service_modules

from shared.models import MenuItem, Tenant, User, UserRole
from shared.security import create_access_token

EXPECTED_FR5_STATUSES: frozenset[str] = frozenset({"empty", "occupied", "awaiting_order"})


async def _load_seeded_actors(
    isolated_db: IsolatedTestDB,
) -> tuple[dict[str, Tenant], dict[str, User]]:
    async with isolated_db.admin_session_factory() as session:
        tenants = (await session.execute(select(Tenant))).scalars().all()
        users = (await session.execute(select(User))).scalars().all()
    return {t.slug: t for t in tenants}, {u.email: u for u in users}


@pytest.mark.asyncio
async def test_isolated_db_tables_clean_state_qr_links_and_order_billing_lifecycle(
    seeded_isolated_db: IsolatedTestDB,
) -> None:
    """Verify GET /api/v1/tables state & QR links across Postgres RLS, Order, and Billing."""
    tenants_by_slug, users_by_email = await _load_seeded_actors(seeded_isolated_db)
    bistro = tenants_by_slug["bistro-istanbul"]
    aegean = tenants_by_slug["aegean-kitchen"]

    bistro_waiter = users_by_email["waiter@bistro.local"]
    bistro_chef = users_by_email["chef@bistro.local"]
    bistro_cashier = users_by_email["cashier@bistro.local"]
    bistro_manager = users_by_email["manager@bistro.local"]
    aegean_waiter = users_by_email["waiter@aegean.local"]
    assert aegean_waiter.tenant_id == aegean.id

    async with seeded_isolated_db.tenant_session(bistro.id) as session_a:
        orderable_item = (
            await session_a.execute(
                select(MenuItem)
                .where(MenuItem.stock_qty >= 5, MenuItem.is_available.is_(True))
                .order_by(MenuItem.name.asc())
            )
        ).scalars().first()
        assert orderable_item is not None

    redis = InMemoryRedis(healthy=True)
    menu_cfg, create_menu_app = load_service_modules(
        "menu-stock-service", "MenuStockServiceSettings"
    )
    order_cfg, create_order_app = load_service_modules("order-service", "OrderServiceSettings")
    billing_cfg, create_billing_app = load_service_modules(
        "billing-reports-service", "BillingReportsServiceSettings"
    )

    menu_settings = menu_cfg(jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET)
    menu_app = create_menu_app(
        menu_settings,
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

    def _hdrs(user: User, role: UserRole) -> dict[str, str]:
        token = create_access_token(
            user_id=user.id,
            tenant_id=user.tenant_id,
            role=role,
            settings=menu_settings,
        )
        return {"Authorization": f"Bearer {token}"}

    waiter_hdrs = _hdrs(bistro_waiter, UserRole.WAITER)
    chef_hdrs = _hdrs(bistro_chef, UserRole.CHEF)
    cashier_hdrs = _hdrs(bistro_cashier, UserRole.CASHIER)
    manager_hdrs = _hdrs(bistro_manager, UserRole.MANAGER)
    aegean_hdrs = _hdrs(aegean_waiter, UserRole.WAITER)

    async with (
        AsyncClient(transport=ASGITransport(app=menu_app), base_url="http://menu") as menu_client,
        AsyncClient(
            transport=ASGITransport(app=order_app), base_url="http://order"
        ) as order_client,
        AsyncClient(
            transport=ASGITransport(app=billing_app), base_url="http://billing"
        ) as billing_client,
    ):
        # 1. RBAC & RLS isolation checks on GET /api/v1/tables
        assert (await menu_client.get("/api/v1/tables", headers=chef_hdrs)).status_code == 403

        cashier_res = await menu_client.get("/api/v1/tables", headers=cashier_hdrs)
        assert cashier_res.status_code == 200
        assert cashier_res.headers.get("cache-control") == "no-store"
        cashier_tables = cashier_res.json()["items"]
        assert len(cashier_tables) == 12
        assert all(item["qr_path"] is None for item in cashier_tables)

        waiter_res = await menu_client.get("/api/v1/tables", headers=waiter_hdrs)
        assert waiter_res.status_code == 200
        assert waiter_res.headers.get("cache-control") == "no-store"
        bistro_tables = waiter_res.json()["items"]
        assert len(bistro_tables) == 12
        assert [t["table_number"] for t in bistro_tables] == list(range(1, 13))

        mgr_res = await menu_client.get("/api/v1/tables", headers=manager_hdrs)
        assert mgr_res.status_code == 200
        assert len(mgr_res.json()["items"]) == 12

        aegean_res = await menu_client.get("/api/v1/tables", headers=aegean_hdrs)
        assert aegean_res.status_code == 200
        aegean_tables = aegean_res.json()["items"]
        assert len(aegean_tables) == 12
        assert {t["id"] for t in bistro_tables}.isdisjoint({t["id"] for t in aegean_tables})

        # 2. Every single Bistro table's qr_path resolves cleanly on order-service QR menu
        for table in bistro_tables:
            assert table["status"] in EXPECTED_FR5_STATUSES
            qr_path = table["qr_path"]
            assert isinstance(qr_path, str) and qr_path.startswith("/qr/")
            qr_token = qr_path.removeprefix("/qr/")

            qr_menu_res = await order_client.get(f"/api/v1/qr/{qr_token}/menu")
            assert qr_menu_res.status_code == 200, (
                f"Table {table['table_number']} qr_path failed: {qr_menu_res.text}"
            )
            qr_menu = qr_menu_res.json()
            assert qr_menu["tenant_name"] == "Bistro Istanbul"
            assert qr_menu["table_id"] == table["id"]
            assert qr_menu["table_number"] == table["table_number"]
            assert qr_menu["table_name"] == table["name"]

        # 3. Full lifecycle: QR order -> awaiting_order -> KDS ready -> occupied -> close -> empty
        table5 = next(t for t in bistro_tables if t["table_number"] == 5)
        table5_id = table5["id"]
        table5_old_token = table5["qr_path"].removeprefix("/qr/")
        assert table5["status"] == "empty"

        qr_order = await order_client.post(
            f"/api/v1/qr/{table5_old_token}/orders",
            headers={"Idempotency-Key": str(uuid4())},
            json={"items": [{"menu_item_id": str(orderable_item.id), "quantity": 1}]},
        )
        assert qr_order.status_code == 201, qr_order.text
        order_id = qr_order.json()["order_id"]

        after_order = (await menu_client.get("/api/v1/tables", headers=waiter_hdrs)).json()["items"]
        assert next(t for t in after_order if t["id"] == table5_id)["status"] == "awaiting_order"

        ready_res = await order_client.patch(
            f"/api/v1/orders/{order_id}/ready",
            headers=chef_hdrs,
        )
        assert ready_res.status_code == 200, ready_res.text

        after_ready = (await menu_client.get("/api/v1/tables", headers=waiter_hdrs)).json()["items"]
        assert next(t for t in after_ready if t["id"] == table5_id)["status"] == "occupied"

        close_res = await billing_client.post(
            "/api/v1/bills/close",
            headers=cashier_hdrs,
            json={"table_id": table5_id, "payment_method": "card"},
        )
        assert close_res.status_code == 201, close_res.text

        after_close = (await menu_client.get("/api/v1/tables", headers=waiter_hdrs)).json()["items"]
        assert next(t for t in after_close if t["id"] == table5_id)["status"] == "empty"

        # 4. Rotating Table 5 QR invalidates old token and refreshes GET /api/v1/tables qr_path
        rot_res = await menu_client.post(
            f"/api/v1/tables/{table5_id}/qr-token/rotate",
            headers=manager_hdrs,
        )
        assert rot_res.status_code == 200, rot_res.text
        assert rot_res.json()["qr_version"] == 2

        after_rotate = (
            await menu_client.get("/api/v1/tables", headers=waiter_hdrs)
        ).json()["items"]
        rotated_t5 = next(t for t in after_rotate if t["id"] == table5_id)
        assert rotated_t5["qr_version"] == 2
        table5_new_token = rotated_t5["qr_path"].removeprefix("/qr/")
        assert table5_new_token != table5_old_token

        assert (await order_client.get(f"/api/v1/qr/{table5_old_token}/menu")).status_code == 401
        new_menu_res = await order_client.get(f"/api/v1/qr/{table5_new_token}/menu")
        assert new_menu_res.status_code == 200
        assert new_menu_res.json()["table_id"] == table5_id


@pytest.mark.asyncio
async def test_live_tls_tables_clean_state_and_qr_links(live_tls_base_url: str) -> None:
    """Non-destructive verification of GET /api/v1/tables state & QR links over Nginx TLS 1.3."""
    api_base = f"{live_tls_base_url}/api/v1"
    password = os.getenv("SEED_DEFAULT_PASSWORD", DEFAULT_DEMO_PASSWORD)
    sessions_to_logout: list[tuple[str, str]] = []

    async with httpx.AsyncClient(verify=False, timeout=15.0) as client:
        try:
            menu_ready = await client.get(f"{api_base}/menu/readyz")
            order_ready = await client.get(f"{api_base}/orders/readyz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live Nginx TLS stack unreachable at {live_tls_base_url}: {exc}")
        if menu_ready.status_code != 200 or order_ready.status_code != 200:
            pytest.skip("Live menu-stock-service or order-service is not ready.")

        async def _login(tenant_slug: str, email: str) -> str:
            resp = await client.post(
                f"{api_base}/auth/login",
                json={"tenant_slug": tenant_slug, "email": email, "password": password},
            )
            assert resp.status_code == 200, f"Login failed for {email}: {resp.text}"
            body = resp.json()
            sessions_to_logout.append((body["access_token"], body["refresh_token"]))
            return str(body["access_token"])

        try:
            waiter_tok = await _login("bistro-istanbul", "waiter@bistro.local")
            manager_tok = await _login("bistro-istanbul", "manager@bistro.local")
            cashier_tok = await _login("bistro-istanbul", "cashier@bistro.local")
            chef_tok = await _login("bistro-istanbul", "chef@bistro.local")
            aegean_tok = await _login("aegean-kitchen", "waiter@aegean.local")

            assert (await client.get(f"{api_base}/tables")).status_code == 401
            assert (
                await client.get(
                    f"{api_base}/tables",
                    headers={"Authorization": f"Bearer {chef_tok}"},
                )
            ).status_code == 403

            waiter_res = await client.get(
                f"{api_base}/tables",
                headers={
                    "Authorization": f"Bearer {waiter_tok}",
                    "Origin": "https://localhost",
                },
            )
            assert waiter_res.status_code == 200, waiter_res.text
            assert waiter_res.headers.get("cache-control") == "no-store"
            assert waiter_res.headers.get("access-control-allow-origin") == "https://localhost"

            waiter_tables = waiter_res.json()["items"]
            assert len(waiter_tables) >= 12
            table_numbers = [t["table_number"] for t in waiter_tables]
            assert table_numbers == sorted(table_numbers)
            for t in waiter_tables:
                assert "tenant_id" not in t
                assert t["status"] in EXPECTED_FR5_STATUSES
                assert isinstance(t["qr_path"], str) and t["qr_path"].startswith("/qr/")
                UUID(t["id"])

            mgr_res = await client.get(
                f"{api_base}/tables",
                headers={"Authorization": f"Bearer {manager_tok}"},
            )
            assert mgr_res.status_code == 200
            assert len(mgr_res.json()["items"]) == len(waiter_tables)

            cashier_res = await client.get(
                f"{api_base}/tables",
                headers={"Authorization": f"Bearer {cashier_tok}"},
            )
            assert cashier_res.status_code == 200
            cashier_tables = cashier_res.json()["items"]
            assert [t["id"] for t in cashier_tables] == [t["id"] for t in waiter_tables]
            assert all(t["qr_path"] is None for t in cashier_tables)

            # Sample Table 1 and Table 5 qr_path links against live order-service QR menu
            for target_num in (1, 5):
                table = next(t for t in waiter_tables if t["table_number"] == target_num)
                token = table["qr_path"].removeprefix("/qr/")
                qr_menu_res = await client.get(f"{api_base}/qr/{token}/menu")
                assert qr_menu_res.status_code == 200, qr_menu_res.text
                qr_menu = qr_menu_res.json()
                assert qr_menu["tenant_name"] == "Bistro Istanbul"
                assert qr_menu["table_id"] == table["id"]
                assert qr_menu["table_number"] == table["table_number"]
                assert all("stock_qty" not in item for item in qr_menu["items"])

                qr_detail_res = await client.get(
                    f"{api_base}/tables/{table['id']}/qr-token",
                    headers={"Authorization": f"Bearer {waiter_tok}"},
                )
                assert qr_detail_res.status_code == 200
                assert qr_detail_res.json()["table_id"] == table["id"]
                assert qr_detail_res.json()["qr_version"] == table["qr_version"]

            # Cross-tenant isolation on live stack
            aegean_res = await client.get(
                f"{api_base}/tables",
                headers={"Authorization": f"Bearer {aegean_tok}"},
            )
            assert aegean_res.status_code == 200
            aegean_tables = aegean_res.json()["items"]
            assert len(aegean_tables) >= 12
            assert {t["id"] for t in waiter_tables}.isdisjoint(
                {t["id"] for t in aegean_tables}
            )
            aegean_t1 = aegean_tables[0]
            aegean_t1_tok = aegean_t1["qr_path"].removeprefix("/qr/")
            aegean_qr_res = await client.get(f"{api_base}/qr/{aegean_t1_tok}/menu")
            assert aegean_qr_res.status_code == 200
            assert aegean_qr_res.json()["tenant_name"] == "Aegean Kitchen"
        finally:
            for access_tok, refresh_tok in sessions_to_logout:
                await client.post(
                    f"{api_base}/auth/logout",
                    headers={"Authorization": f"Bearer {access_tok}"},
                    json={"refresh_token": refresh_tok},
                )
