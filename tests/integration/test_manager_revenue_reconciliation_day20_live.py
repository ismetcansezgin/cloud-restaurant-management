"""Day 20 live integration test: Manager revenue charts match billing-reports-service SQL.

Runs against the live Docker Compose stack (PostgreSQL with RLS + Nginx TLS 1.3):
1. Inserts deterministic multi-day seeded test bills/orders (`2026-11-09`..`2026-11-15` UTC)
   for both tenants (`bistro-istanbul` and `aegean-kitchen`), covering:
   - Multi-day `cash` + `card` closed bills, UTC midnight boundaries (`23:59:59Z` vs `00:00:00Z`),
     a zero-revenue gap day (`2026-11-12`), mid-week price changes, excluded `cancelled` orders,
     and overlapping Tenant B bills.
2. Executes independent raw PostgreSQL SQL aggregations (`query_sql_revenue_truth`) under
   real `restaurant_app` RLS tenant context.
3. Queries `GET /api/v1/reports/revenue` over Nginx TLS 1.3 across full, single-day, gap-day,
   widened, and `top_limit=2` windows and asserts zero cent discrepancies against SQL for
   both tenants, plus `Cache-Control: no-store`, RBAC (`403`), and `400` validation.
4. Executes a live Cashier close-bill flow on today's UTC date and verifies today's Manager
   revenue report immediately reflects the closed check and still matches PostgreSQL SQL.
5. Cleans up all synthetic `2026-11-*` test rows in `finally` to leave the DB pristine.
"""

from __future__ import annotations

import os
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from urllib.parse import urlparse
from uuid import uuid4

import httpx
import pytest
from scripts.verify_manager_revenue_sql import (
    GAP_DAY,
    WINDOW_FROM,
    WINDOW_TO,
    build_multiday_revenue_seed_dataset,
    cleanup_multiday_revenue_data,
    query_sql_revenue_truth,
    reconcile_revenue_report_with_sql,
    seed_multiday_revenue_data,
)

from shared.config import BaseServiceSettings
from shared.db import create_db_engine, create_session_factory

TWO_PLACES = Decimal("0.01")


def _quantize(value: Decimal) -> Decimal:
    return value.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


@pytest.mark.asyncio
async def test_day20_manager_revenue_charts_match_postgresql_sql_live(
    live_tls_base_url: str,
) -> None:
    parsed = urlparse(live_tls_base_url)
    if parsed.scheme != "https" or not parsed.netloc:
        pytest.skip(f"LIVE_TLS_BASE_URL must be HTTPS, got {live_tls_base_url!r}")

    settings = BaseServiceSettings()
    admin_url = os.getenv("DATABASE_ADMIN_URL") or settings.database_admin_url
    app_url = os.getenv("DATABASE_URL") or settings.database_url
    password = os.getenv("SEED_DEFAULT_PASSWORD", "DemoPass123!")

    async with httpx.AsyncClient(verify=False, timeout=15.0) as client:
        try:
            gw = await client.get(f"{live_tls_base_url}/healthz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live Nginx gateway not reachable at {live_tls_base_url}: {exc}")
        assert gw.status_code == 200

        # 1. Authenticate Tenant A (manager, waiter, chef, cashier) and Tenant B (manager)
        tokens: dict[str, str] = {}
        for key, slug, email in (
            ("manager_a", "bistro-istanbul", "manager@bistro.local"),
            ("waiter_a", "bistro-istanbul", "waiter@bistro.local"),
            ("chef_a", "bistro-istanbul", "chef@bistro.local"),
            ("cashier_a", "bistro-istanbul", "cashier@bistro.local"),
            ("manager_b", "aegean-kitchen", "manager@aegean.local"),
        ):
            res = await client.post(
                f"{live_tls_base_url}/api/v1/auth/login",
                json={"tenant_slug": slug, "email": email, "password": password},
            )
            assert res.status_code == 200, f"Login failed for {email}: {res.status_code} {res.text}"
            tokens[key] = res.json()["access_token"]
        headers = {k: {"Authorization": f"Bearer {tok}"} for k, tok in tokens.items()}

        dataset = build_multiday_revenue_seed_dataset()
        admin_engine = create_db_engine(admin_url)
        app_engine = create_db_engine(app_url)
        admin_factory = create_session_factory(admin_engine)
        app_factory = create_session_factory(app_engine)

        try:
            # 2. Seed deterministic multi-day bills/orders into live PostgreSQL
            async with admin_factory() as admin_session:
                async with admin_session.begin():
                    await seed_multiday_revenue_data(admin_session, dataset)

            # 3. Reconcile Tenant A & Tenant B across multi-day, midnight-boundary, gap-day,
            #    widened, and top_limit-sliced windows against independent PostgreSQL SQL
            test_windows: list[tuple[str, str, date, date, int]] = [
                ("manager_a", "bistro-5d", WINDOW_FROM, WINDOW_TO, 10),
                ("manager_a", "bistro-day1-midnight", date(2026, 11, 10), date(2026, 11, 10), 10),
                ("manager_a", "bistro-day2-zero-utc", date(2026, 11, 11), date(2026, 11, 11), 10),
                ("manager_a", "bistro-gap-day", GAP_DAY, GAP_DAY, 10),
                ("manager_a", "bistro-widened-7d", date(2026, 11, 9), date(2026, 11, 15), 10),
                ("manager_a", "bistro-top2", WINDOW_FROM, WINDOW_TO, 2),
                ("manager_b", "aegean-5d", WINDOW_FROM, WINDOW_TO, 10),
                ("manager_b", "aegean-bistro-gap-day", GAP_DAY, GAP_DAY, 10),
            ]
            tenant_by_key = {
                "manager_a": dataset.tenant_a_id,
                "manager_b": dataset.tenant_b_id,
            }

            for role_key, label, d_from, d_to, top_limit in test_windows:
                api_res = await client.get(
                    f"{live_tls_base_url}/api/v1/reports/revenue",
                    params={
                        "from": d_from.isoformat(),
                        "to": d_to.isoformat(),
                        "top_limit": top_limit,
                    },
                    headers=headers[role_key],
                )
                assert api_res.status_code == 200, f"{label}: {api_res.status_code} {api_res.text}"
                assert api_res.headers.get("cache-control") == "no-store"

                async with app_factory() as app_session:
                    async with app_session.begin():
                        sql_truth = await query_sql_revenue_truth(
                            app_session,
                            tenant_id=tenant_by_key[role_key],
                            date_from=d_from,
                            date_to=d_to,
                            top_limit=top_limit,
                        )

                diffs = reconcile_revenue_report_with_sql(api_res.json(), sql_truth)
                assert diffs == [], f"SQL reconciliation drift on {label}: {diffs}"

            # 4. Assert exact known multi-day headline figures for Bistro 5-day window
            bistro_5d = (
                await client.get(
                    f"{live_tls_base_url}/api/v1/reports/revenue",
                    params={
                        "from": WINDOW_FROM.isoformat(),
                        "to": WINDOW_TO.isoformat(),
                        "top_limit": 10,
                    },
                    headers=headers["manager_a"],
                )
            ).json()
            assert bistro_5d["summary"]["total_revenue"] == "3498.06"
            assert bistro_5d["summary"]["closed_bill_count"] == 6
            assert bistro_5d["summary"]["payment_breakdown"] == {
                "cash": "1419.06",
                "card": "2079.00",
            }
            assert [pt["bill_count"] for pt in bistro_5d["daily_series"]] == [2, 1, 0, 2, 1]

            # 5. RBAC enforcement (waiter/chef/cashier -> 403) & date validation (400)
            for denied_key in ("waiter_a", "chef_a", "cashier_a"):
                denied_res = await client.get(
                    f"{live_tls_base_url}/api/v1/reports/revenue",
                    params={"from": WINDOW_FROM.isoformat(), "to": WINDOW_TO.isoformat()},
                    headers=headers[denied_key],
                )
                assert denied_res.status_code == 403

            invalid_range = await client.get(
                f"{live_tls_base_url}/api/v1/reports/revenue",
                params={"from": "2026-11-14", "to": "2026-11-10"},
                headers=headers["manager_a"],
            )
            assert invalid_range.status_code == 400

            # 6. Live operational delta: close 1 fresh bill today and reconcile today's SQL vs API
            today_utc = datetime.now(UTC).date()
            before_today = (
                await client.get(
                    f"{live_tls_base_url}/api/v1/reports/revenue",
                    params={"from": today_utc.isoformat(), "to": today_utc.isoformat()},
                    headers=headers["manager_a"],
                )
            ).json()
            before_rev = Decimal(before_today["summary"]["total_revenue"])
            before_count = int(before_today["summary"]["closed_bill_count"])

            tables_res = await client.get(
                f"{live_tls_base_url}/api/v1/tables",
                headers=headers["waiter_a"],
            )
            active_res = await client.get(
                f"{live_tls_base_url}/api/v1/bills/active",
                headers=headers["cashier_a"],
            )
            busy_ids = {r["table_id"] for r in active_res.json()["tables"]}
            empty_table = next(
                t
                for t in tables_res.json()["items"]
                if t["status"] == "empty" and t["id"] not in busy_ids
            )
            menu_res = await client.get(
                f"{live_tls_base_url}/api/v1/menu",
                headers=headers["waiter_a"],
            )
            menu_item = next(
                i
                for i in menu_res.json()["items"]
                if i.get("is_available") and int(i.get("stock_qty", 0)) >= 3
            )

            order_res = await client.post(
                f"{live_tls_base_url}/api/v1/orders",
                headers={**headers["waiter_a"], "Idempotency-Key": str(uuid4())},
                json={
                    "table_id": empty_table["id"],
                    "items": [{"menu_item_id": menu_item["id"], "quantity": 2}],
                },
            )
            assert order_res.status_code == 201, order_res.text
            order_id = order_res.json()["order_id"]

            ready_res = await client.patch(
                f"{live_tls_base_url}/api/v1/orders/{order_id}/ready",
                headers=headers["chef_a"],
            )
            assert ready_res.status_code == 200, ready_res.text

            close_res = await client.post(
                f"{live_tls_base_url}/api/v1/bills/close",
                headers=headers["cashier_a"],
                json={"table_id": empty_table["id"], "payment_method": "card"},
            )
            assert close_res.status_code == 201, close_res.text
            closed_grand = Decimal(close_res.json()["grand_total"])

            after_today_res = await client.get(
                f"{live_tls_base_url}/api/v1/reports/revenue",
                params={"from": today_utc.isoformat(), "to": today_utc.isoformat()},
                headers=headers["manager_a"],
            )
            assert after_today_res.status_code == 200
            assert after_today_res.headers.get("cache-control") == "no-store"
            after_today = after_today_res.json()
            assert int(after_today["summary"]["closed_bill_count"]) == before_count + 1
            assert Decimal(after_today["summary"]["total_revenue"]) == _quantize(
                before_rev + closed_grand
            )

            async with app_factory() as app_session:
                async with app_session.begin():
                    today_sql_truth = await query_sql_revenue_truth(
                        app_session,
                        tenant_id=dataset.tenant_a_id,
                        date_from=today_utc,
                        date_to=today_utc,
                        top_limit=10,
                    )
            assert reconcile_revenue_report_with_sql(after_today, today_sql_truth) == []
        finally:
            async with admin_factory() as admin_session:
                async with admin_session.begin():
                    await cleanup_multiday_revenue_data(admin_session, dataset)
            await app_engine.dispose()
            await admin_engine.dispose()
