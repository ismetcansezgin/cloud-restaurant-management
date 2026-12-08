"""Live integration tests for Day 06 isolated test DB fixture and Nginx menu/billing upstreams."""

from __future__ import annotations

from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select, text
from tests.conftest import IsolatedTestDB

from shared.models import MenuItem, Tenant


@pytest.mark.asyncio
async def test_isolated_db_fixture_applies_alembic_rls_and_isolates_tenants(
    seeded_isolated_db: IsolatedTestDB,
) -> None:
    assert seeded_isolated_db.db_name.startswith("restaurant_saas_test_")

    # Verify app role inside the isolated DB is non-superuser and cannot bypass RLS.
    async with seeded_isolated_db.app_session_factory() as app_session:
        role_row = (
            await app_session.execute(
                text(
                    "SELECT current_database(), current_user, rolsuper, rolbypassrls "
                    "FROM pg_roles WHERE rolname = current_user"
                )
            )
        ).one()
        assert role_row[0] == seeded_isolated_db.db_name
        assert role_row[2] is False
        assert role_row[3] is False

    # Look up both seeded tenants via admin session.
    async with seeded_isolated_db.admin_session_factory() as admin_session:
        tenants = (await admin_session.execute(select(Tenant))).scalars().all()
        by_slug = {tenant.slug: tenant for tenant in tenants}
        assert set(by_slug.keys()) == {"bistro-istanbul", "aegean-kitchen"}

    bistro_id = by_slug["bistro-istanbul"].id
    aegean_id = by_slug["aegean-kitchen"].id

    # Tenant A session sees only Tenant A rows (15 seeded menu items) and can write safely.
    async with seeded_isolated_db.tenant_session(bistro_id) as session_a:
        bistro_items = (await session_a.execute(select(MenuItem))).scalars().all()
        assert len(bistro_items) == 15
        assert all(item.tenant_id == bistro_id for item in bistro_items)

        session_a.add(
            MenuItem(
                id=uuid4(),
                tenant_id=bistro_id,
                name="Isolated Fixture Test Dish",
                category="Specials",
                description="Exists only inside the temporary isolated test database.",
                price=Decimal("99.00"),
                stock_qty=5,
                is_available=True,
            )
        )

    # Tenant B session sees strictly its own 15 items (zero leakage from Tenant A's write).
    async with seeded_isolated_db.tenant_session(aegean_id) as session_b:
        aegean_items = (await session_b.execute(select(MenuItem))).scalars().all()
        assert len(aegean_items) == 15
        assert all(item.tenant_id == aegean_id for item in aegean_items)


@pytest.mark.asyncio
async def test_nginx_menu_stock_and_billing_upstreams_route_all_prefixes(
    live_tls_base_url: str,
) -> None:
    async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
        try:
            menu_health = await client.get(f"{live_tls_base_url}/api/v1/menu/healthz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live Nginx gateway not reachable at {live_tls_base_url}: {exc}")

        assert menu_health.status_code == 200
        assert menu_health.json().get("service") == "menu-stock-service"
        # Confirm server-level security headers were not clobbered on location blocks.
        assert "strict-transport-security" in menu_health.headers
        assert menu_health.headers.get("x-content-type-options") == "nosniff"

        for menu_path in ("/api/v1/tables", "/api/v1/audit-logs"):
            resp = await client.get(f"{live_tls_base_url}{menu_path}")
            assert resp.status_code not in (502, 503, 504), (
                f"Nginx failed to reach menu-stock-service for {menu_path}: "
                f"{resp.status_code} {resp.text}"
            )
            assert "strict-transport-security" in resp.headers

        bills_health = await client.get(f"{live_tls_base_url}/api/v1/bills/healthz")
        assert bills_health.status_code == 200
        assert bills_health.json() == {"status": "ok", "service": "billing-reports-service"}
        assert "strict-transport-security" in bills_health.headers
        assert bills_health.headers.get("x-content-type-options") == "nosniff"

        bills_ready = await client.get(f"{live_tls_base_url}/api/v1/bills/readyz")
        assert bills_ready.status_code == 200
        assert bills_ready.json()["checks"] == {"postgres": True, "redis": True}

        # /api/v1/reports/* must reach billing-reports-service (not Nginx 502/503).
        reports_resp = await client.get(f"{live_tls_base_url}/api/v1/reports/revenue")
        assert reports_resp.status_code not in (502, 503, 504), (
            f"Nginx failed to reach billing-reports-service for /api/v1/reports/revenue: "
            f"{reports_resp.status_code} {reports_resp.text}"
        )
        assert "strict-transport-security" in reports_resp.headers
