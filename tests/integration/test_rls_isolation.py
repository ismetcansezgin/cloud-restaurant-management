"""Live PostgreSQL Row-Level Security (RLS) multi-tenant isolation integration tests."""

from __future__ import annotations

import os
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from shared.db import create_db_engine, create_session_factory, set_tenant_context
from shared.models import MenuItem, Tenant


def _get_live_urls() -> tuple[str, str]:
    admin_url = os.getenv("DATABASE_ADMIN_URL")
    app_url = os.getenv("DATABASE_URL")
    if not admin_url or not app_url:
        pytest.skip(
            "DATABASE_ADMIN_URL and DATABASE_URL must be set for live PostgreSQL RLS tests."
        )
    return admin_url, app_url


@pytest.mark.asyncio
async def test_live_postgres_rls_enforces_tenant_isolation() -> None:
    admin_url, app_url = _get_live_urls()
    admin_engine = create_db_engine(admin_url)
    app_engine = create_db_engine(app_url)

    try:
        async with admin_engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception as exc:
        await admin_engine.dispose()
        await app_engine.dispose()
        pytest.skip(f"PostgreSQL instance not reachable: {exc}")

    tenant_a_id = uuid4()
    tenant_b_id = uuid4()

    try:
        admin_factory = create_session_factory(admin_engine)
        app_factory = create_session_factory(app_engine)

        # Verify app role cannot bypass RLS.
        async with app_factory() as app_session:
            role_row = (
                await app_session.execute(
                    text(
                        "SELECT rolsuper, rolbypassrls FROM pg_roles "
                        "WHERE rolname = current_user"
                    )
                )
            ).one()
            assert role_row.rolsuper is False
            assert role_row.rolbypassrls is False

        # Seed two tenants and one menu item per tenant using admin role.
        async with admin_factory() as admin_session:
            async with admin_session.begin():
                admin_session.add_all(
                    [
                        Tenant(
                            id=tenant_a_id,
                            slug=f"rls-a-{tenant_a_id.hex[:8]}",
                            name="Tenant A",
                        ),
                        Tenant(
                            id=tenant_b_id,
                            slug=f"rls-b-{tenant_b_id.hex[:8]}",
                            name="Tenant B",
                        ),
                    ]
                )
                await admin_session.flush()
                admin_session.add_all(
                    [
                        MenuItem(
                            tenant_id=tenant_a_id,
                            name="Tenant A Kebap",
                            category="Main",
                            price=180,
                            stock_qty=10,
                        ),
                        MenuItem(
                            tenant_id=tenant_b_id,
                            name="Tenant B Pizza",
                            category="Main",
                            price=200,
                            stock_qty=5,
                        ),
                    ]
                )

        # 1. Fail-closed: without app.tenant_id set, restaurant_app sees zero rows.
        async with app_factory() as app_session:
            async with app_session.begin():
                rows = (await app_session.execute(select(MenuItem))).scalars().all()
                assert rows == []

        # 2. Bound to Tenant A: only Tenant A items are visible; Tenant B is invisible.
        async with app_factory() as app_session:
            async with app_session.begin():
                await set_tenant_context(app_session, tenant_a_id)
                rows = (await app_session.execute(select(MenuItem))).scalars().all()
                assert len(rows) == 1
                assert rows[0].tenant_id == tenant_a_id
                assert rows[0].name == "Tenant A Kebap"

        # 3. Cross-tenant INSERT blocked by RLS WITH CHECK policy.
        with pytest.raises(DBAPIError):
            async with app_factory() as app_session:
                async with app_session.begin():
                    await set_tenant_context(app_session, tenant_a_id)
                    app_session.add(
                        MenuItem(
                            tenant_id=tenant_b_id,
                            name="Cross-Tenant Smuggled Item",
                            category="Main",
                            price=99,
                            stock_qty=1,
                        )
                    )
                    await app_session.flush()
    finally:
        async with admin_factory() as cleanup_session:
            async with cleanup_session.begin():
                await cleanup_session.execute(
                    text("DELETE FROM tenants WHERE id IN (:a, :b)"),
                    {"a": str(tenant_a_id), "b": str(tenant_b_id)},
                )
        await admin_engine.dispose()
        await app_engine.dispose()
