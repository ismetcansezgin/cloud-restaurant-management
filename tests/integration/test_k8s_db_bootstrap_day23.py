"""Day 23 PostgreSQL integration tests for `scripts/run_db_bootstrap.py`.

Exercises the exact entrypoint invoked by `k8s/base/db-migrate-job.yaml` against an isolated
PostgreSQL 16 database:
1. Run with `RUN_DEMO_SEED=false`: applies `alembic upgrade head`, keeps `tenants` empty (0 rows).
2. Run with `RUN_DEMO_SEED=true` (`APP_ENV=staging`): applies idempotent demo seed creating
   2 tenants, 8 staff users, 24 dining tables, and 30 menu items.
3. Repeat with `RUN_DEMO_SEED=true`: confirms zero duplicate rows and exact counts unchanged.
"""

from __future__ import annotations

import pytest
from scripts.run_db_bootstrap import BootstrapConfig, run_bootstrap
from sqlalchemy import func, select
from tests.conftest import IsolatedTestDB

from shared.models import MenuItem, RestaurantTable, Tenant, User


@pytest.mark.asyncio
async def test_k8s_db_bootstrap_migrates_and_seeds_idempotently(
    isolated_test_db: IsolatedTestDB,
) -> None:
    """Verify migrate-only, first seed, and idempotent repeat bootstrap runs on PostgreSQL 16."""
    # 1. Migrate only (no demo seed)
    res_migrate = await run_bootstrap(
        BootstrapConfig(
            database_admin_url=isolated_test_db.admin_url,
            run_demo_seed=False,
            app_env="production",
            wait_timeout_seconds=15.0,
            wait_interval_seconds=0.5,
        )
    )
    assert res_migrate.migrated is True
    assert res_migrate.seeded is False
    assert res_migrate.seed_summary is None

    async with isolated_test_db.admin_session_factory() as session:
        assert int((await session.execute(select(func.count(Tenant.id)))).scalar_one()) == 0

    # 2. Migrate + demo seed in staging
    res_seed_1 = await run_bootstrap(
        BootstrapConfig(
            database_admin_url=isolated_test_db.admin_url,
            run_demo_seed=True,
            app_env="staging",
            wait_timeout_seconds=15.0,
            wait_interval_seconds=0.5,
        )
    )
    assert res_seed_1.migrated is True
    assert res_seed_1.seeded is True
    assert res_seed_1.seed_summary is not None
    assert res_seed_1.seed_summary.tenants_created == 2
    assert res_seed_1.seed_summary.users_created == 8
    assert res_seed_1.seed_summary.tables_created == 24
    assert res_seed_1.seed_summary.menu_items_created == 30

    # 3. Idempotent re-run produces zero duplicate rows
    res_seed_2 = await run_bootstrap(
        BootstrapConfig(
            database_admin_url=isolated_test_db.admin_url,
            run_demo_seed=True,
            app_env="staging",
            wait_timeout_seconds=15.0,
            wait_interval_seconds=0.5,
        )
    )
    assert res_seed_2.migrated is True
    assert res_seed_2.seeded is True
    assert res_seed_2.seed_summary is not None
    assert res_seed_2.seed_summary.tenants_created == 0
    assert res_seed_2.seed_summary.tenants_existing == 2
    assert res_seed_2.seed_summary.users_created == 0
    assert res_seed_2.seed_summary.users_existing == 8
    assert res_seed_2.seed_summary.tables_created == 0
    assert res_seed_2.seed_summary.tables_existing == 24
    assert res_seed_2.seed_summary.menu_items_created == 0
    assert res_seed_2.seed_summary.menu_items_existing == 30

    async with isolated_test_db.admin_session_factory() as session:
        assert int((await session.execute(select(func.count(Tenant.id)))).scalar_one()) == 2
        assert int((await session.execute(select(func.count(User.id)))).scalar_one()) == 8
        assert (
            int((await session.execute(select(func.count(RestaurantTable.id)))).scalar_one()) == 24
        )
        assert int((await session.execute(select(func.count(MenuItem.id)))).scalar_one()) == 30
