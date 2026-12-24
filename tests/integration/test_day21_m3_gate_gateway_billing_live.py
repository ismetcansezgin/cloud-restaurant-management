"""Day 21 Milestone 3 Gate live integration test: Nginx gateway + billing/revenue walkthrough.

Verifies `@aydin-eng`'s Milestone 3 Gate guarantees against the live Docker Compose stack
behind Nginx TLS 1.3 (`https://localhost`):
1. All 5 role SPA routes (`/login`, `/waiter`, `/kds`, `/cashier`, `/manager`) plus a live
   signed `/qr/<token>` route serve `200 text/html` with `Cache-Control: no-cache, no-store,
   must-revalidate` and HSTS/security headers, while unknown `/api/*` paths return JSON `404`.
2. Full end-to-end Waiter + Customer QR -> KDS -> Cashier (`409` unready block, `201` close,
   `409` empty re-close) -> Manager Revenue Report cycle confirms:
   - `Cache-Control: no-store` on every `billing-reports-service` endpoint (`/bills/active`,
     `/bills/table/{id}`, `/bills/close` on both `409` and `201`, `/bills/history`,
     `/bills/{id}`, and `/reports/revenue`).
   - Exact revenue increment on today's Manager report reconciled against live PostgreSQL SQL.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from urllib.parse import urlparse
from uuid import uuid4

import httpx
import pytest
from scripts.seed import build_seed_plan
from scripts.verify_manager_revenue_sql import (
    query_sql_revenue_truth,
    reconcile_revenue_report_with_sql,
)

from shared.config import BaseServiceSettings
from shared.db import create_db_engine, create_session_factory

TWO_PLACES = Decimal("0.01")


def _quantize(value: Decimal) -> Decimal:
    return value.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


@pytest.mark.asyncio
async def test_day21_m3_gate_nginx_spa_headers_and_billing_revenue_walkthrough_live(
    live_tls_base_url: str,
) -> None:
    parsed = urlparse(live_tls_base_url)
    if parsed.scheme != "https" or not parsed.netloc:
        pytest.skip(f"LIVE_TLS_BASE_URL must be HTTPS, got {live_tls_base_url!r}")

    settings = BaseServiceSettings()
    app_url = os.getenv("DATABASE_URL") or settings.database_url
    password = os.getenv("SEED_DEFAULT_PASSWORD", "DemoPass123!")
    bistro_id = next(s.id for s in build_seed_plan() if s.slug == "bistro-istanbul")

    async with httpx.AsyncClient(verify=False, timeout=15.0) as client:
        try:
            gw = await client.get(f"{live_tls_base_url}/healthz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live Nginx gateway not reachable at {live_tls_base_url}: {exc}")
        assert gw.status_code == 200

        # 1. Authenticate all 4 Bistro staff roles
        tokens: dict[str, str] = {}
        for role, email in (
            ("waiter", "waiter@bistro.local"),
            ("chef", "chef@bistro.local"),
            ("cashier", "cashier@bistro.local"),
            ("manager", "manager@bistro.local"),
        ):
            res = await client.post(
                f"{live_tls_base_url}/api/v1/auth/login",
                json={"tenant_slug": "bistro-istanbul", "email": email, "password": password},
            )
            assert res.status_code == 200, f"Login failed for {email}: {res.status_code} {res.text}"
            tokens[role] = res.json()["access_token"]
        headers = {k: {"Authorization": f"Bearer {tok}"} for k, tok in tokens.items()}

        # Pick an empty seeded table with zero open bills and obtain its signed QR token
        tables_res = await client.get(
            f"{live_tls_base_url}/api/v1/tables",
            headers=headers["waiter"],
        )
        assert tables_res.status_code == 200
        active_init = await client.get(
            f"{live_tls_base_url}/api/v1/bills/active",
            headers=headers["cashier"],
        )
        assert active_init.status_code == 200
        assert active_init.headers.get("cache-control") == "no-store"
        busy_ids = {r["table_id"] for r in active_init.json()["tables"]}
        table = next(
            t
            for t in tables_res.json()["items"]
            if t["status"] == "empty" and t["id"] not in busy_ids
        )
        table_id = table["id"]
        qr_path = table["qr_path"]
        assert isinstance(qr_path, str) and qr_path.startswith("/qr/")
        qr_token = qr_path.removeprefix("/qr/")

        # 2. Verify all 5 SPA portal routes + live /qr/<token> return non-cached HTML + HSTS
        for spa_route in ("/login", "/waiter", "/kds", "/cashier", "/manager", qr_path):
            spa_res = await client.get(f"{live_tls_base_url}{spa_route}")
            assert spa_res.status_code == 200, f"{spa_route}: {spa_res.status_code}"
            assert "text/html" in spa_res.headers.get("content-type", "")
            cc = spa_res.headers.get("cache-control", "")
            assert "no-store" in cc and "no-cache" in cc, f"{spa_route} Cache-Control={cc!r}"
            assert "max-age=31536000" in spa_res.headers.get("strict-transport-security", "")
            assert spa_res.headers.get("x-content-type-options") == "nosniff"
            assert spa_res.headers.get("x-frame-options") == "SAMEORIGIN"

        # Unknown /api/* path must return JSON 404 from Nginx (never HTML SPA fallback)
        not_found_api = await client.get(f"{live_tls_base_url}/api/v1/m3-gate-nonexistent")
        assert not_found_api.status_code == 404
        assert "application/json" in not_found_api.headers.get("content-type", "")
        assert not_found_api.json().get("gateway") == "nginx"

        # 3. Record today's Manager revenue baseline before walkthrough
        today_utc = datetime.now(UTC).date()
        rev_before_res = await client.get(
            f"{live_tls_base_url}/api/v1/reports/revenue",
            params={"from": today_utc.isoformat(), "to": today_utc.isoformat()},
            headers=headers["manager"],
        )
        assert rev_before_res.status_code == 200
        assert rev_before_res.headers.get("cache-control") == "no-store"
        rev_before = rev_before_res.json()
        before_total = Decimal(rev_before["summary"]["total_revenue"])
        before_count = int(rev_before["summary"]["closed_bill_count"])

        # 4. Waiter order + Customer QR order on same table
        menu_res = await client.get(f"{live_tls_base_url}/api/v1/menu", headers=headers["waiter"])
        assert menu_res.status_code == 200
        item = next(
            i
            for i in menu_res.json()["items"]
            if i.get("is_available") and int(i.get("stock_qty", 0)) >= 4
        )

        waiter_order = await client.post(
            f"{live_tls_base_url}/api/v1/orders",
            headers={**headers["waiter"], "Idempotency-Key": str(uuid4())},
            json={"table_id": table_id, "items": [{"menu_item_id": item["id"], "quantity": 1}]},
        )
        assert waiter_order.status_code == 201, waiter_order.text
        waiter_order_id = waiter_order.json()["order_id"]

        qr_order = await client.post(
            f"{live_tls_base_url}/api/v1/qr/{qr_token}/orders",
            headers={"Idempotency-Key": str(uuid4())},
            json={"items": [{"menu_item_id": item["id"], "quantity": 1}]},
        )
        assert qr_order.status_code == 201, qr_order.text
        qr_order_id = qr_order.json()["order_id"]

        # 5. Chef marks Waiter order ready, leaving QR order pending -> Cashier close returns 409
        r1 = await client.patch(
            f"{live_tls_base_url}/api/v1/orders/{waiter_order_id}/ready",
            headers=headers["chef"],
        )
        assert r1.status_code == 200

        blocked_close = await client.post(
            f"{live_tls_base_url}/api/v1/bills/close",
            headers=headers["cashier"],
            json={"table_id": table_id, "payment_method": "card"},
        )
        assert blocked_close.status_code == 409
        assert blocked_close.headers.get("cache-control") == "no-store"
        assert blocked_close.json()["blocking_order_ids"] == [qr_order_id]

        # 6. Chef marks QR order ready -> Cashier closes merged check (201, no-store)
        r2 = await client.patch(
            f"{live_tls_base_url}/api/v1/orders/{qr_order_id}/ready",
            headers=headers["chef"],
        )
        assert r2.status_code == 200

        preview_res = await client.get(
            f"{live_tls_base_url}/api/v1/bills/table/{table_id}",
            headers=headers["cashier"],
        )
        assert preview_res.status_code == 200
        assert preview_res.headers.get("cache-control") == "no-store"
        assert preview_res.json()["can_close"] is True

        ok_close = await client.post(
            f"{live_tls_base_url}/api/v1/bills/close",
            headers=headers["cashier"],
            json={"table_id": table_id, "payment_method": "card"},
        )
        assert ok_close.status_code == 201, ok_close.text
        assert ok_close.headers.get("cache-control") == "no-store"
        bill = ok_close.json()
        bill_id = bill["bill_id"]
        closed_grand = Decimal(bill["grand_total"])
        assert set(bill["closed_order_ids"]) == {waiter_order_id, qr_order_id}

        # Re-closing empty table returns 409 with Cache-Control: no-store
        empty_reclose = await client.post(
            f"{live_tls_base_url}/api/v1/bills/close",
            headers=headers["cashier"],
            json={"table_id": table_id, "payment_method": "card"},
        )
        assert empty_reclose.status_code == 409
        assert empty_reclose.headers.get("cache-control") == "no-store"

        # Verify bill history & bill detail carry Cache-Control: no-store
        hist_res = await client.get(
            f"{live_tls_base_url}/api/v1/bills/history?limit=10&offset=0",
            headers=headers["cashier"],
        )
        assert hist_res.status_code == 200
        assert hist_res.headers.get("cache-control") == "no-store"
        assert any(row["bill_id"] == bill_id for row in hist_res.json()["items"])

        detail_res = await client.get(
            f"{live_tls_base_url}/api/v1/bills/{bill_id}",
            headers=headers["cashier"],
        )
        assert detail_res.status_code == 200
        assert detail_res.headers.get("cache-control") == "no-store"
        assert detail_res.json()["grand_total"] == bill["grand_total"]

        # 7. Manager revenue report increments by exact closed bill total & matches PostgreSQL SQL
        rev_after_res = await client.get(
            f"{live_tls_base_url}/api/v1/reports/revenue",
            params={"from": today_utc.isoformat(), "to": today_utc.isoformat()},
            headers=headers["manager"],
        )
        assert rev_after_res.status_code == 200
        assert rev_after_res.headers.get("cache-control") == "no-store"
        rev_after = rev_after_res.json()
        assert int(rev_after["summary"]["closed_bill_count"]) == before_count + 1
        assert Decimal(rev_after["summary"]["total_revenue"]) == _quantize(
            before_total + closed_grand
        )

        app_engine = create_db_engine(app_url)
        app_factory = create_session_factory(app_engine)
        try:
            async with app_factory() as app_session:
                async with app_session.begin():
                    sql_truth = await query_sql_revenue_truth(
                        app_session,
                        tenant_id=bistro_id,
                        date_from=today_utc,
                        date_to=today_utc,
                        top_limit=10,
                    )
            assert reconcile_revenue_report_with_sql(rev_after, sql_truth) == []
        finally:
            await app_engine.dispose()
