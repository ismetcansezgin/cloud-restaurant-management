"""Day 19 integration tests verifying BILL_CLOSED audit logs across Postgres RLS & live TLS.

Layer 1 (`seeded_isolated_db`):
    Mounts `order-service`, `billing-reports-service`, and `menu-stock-service` against an
    isolated Alembic-migrated PostgreSQL 16 database under `restaurant_app` RLS. Confirms
    blocked/duplicate close-bill attempts write zero extra `BILL_CLOSED` rows, while real
    cashier bill closures persist exact `user_id`, `tenant_id`, UTC `created_at`, and
    `metadata.grand_total` matching the closed bill receipt, DB row, JSON API, and CSV export.

Layer 2 (`live_tls_base_url`):
    Runs against the live Docker Compose stack behind Nginx TLS 1.3 (`https://localhost`),
    verifying Alt Flow A writes zero `BILL_CLOSED` rows, closing a bill records the exact
    cashier `user_id`, `tenant_id`, timestamp, and `grand_total` in `GET /api/v1/audit-logs`
    (JSON and CSV, `Cache-Control: no-store`), and strict RBAC/tenant isolation hold.
"""

from __future__ import annotations

import csv
import io
import json
import os
import ssl
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from scripts.seed import DEFAULT_DEMO_PASSWORD
from sqlalchemy import select
from tests.conftest import TEST_JWT_SECRET, TEST_QR_SECRET, InMemoryRedis, IsolatedTestDB
from tests.integration.test_concurrent_stock_and_rls import load_service_modules

from shared.audit import AuditAction
from shared.models import AuditLog, Bill, MenuItem, RestaurantTable, Tenant, User, UserRole
from shared.security import create_access_token


def _strict_tls13_context() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.maximum_version = ssl.TLSVersion.TLSv1_3
    return ctx


async def _load_seeded_actors(
    isolated_db: IsolatedTestDB,
) -> tuple[dict[str, Tenant], dict[str, User]]:
    async with isolated_db.admin_session_factory() as session:
        tenants = (await session.execute(select(Tenant))).scalars().all()
        users = (await session.execute(select(User))).scalars().all()
    return {t.slug: t for t in tenants}, {u.email: u for u in users}


@pytest.mark.asyncio
async def test_isolated_db_bill_closed_audit_log_end_to_end_rls_and_csv(
    seeded_isolated_db: IsolatedTestDB,
) -> None:
    """Verify BILL_CLOSED audit rows match receipts, DB bills, JSON API, and CSV under RLS."""
    tenants_by_slug, users_by_email = await _load_seeded_actors(seeded_isolated_db)
    bistro = tenants_by_slug["bistro-istanbul"]
    aegean = tenants_by_slug["aegean-kitchen"]

    bistro_waiter = users_by_email["waiter@bistro.local"]
    bistro_chef = users_by_email["chef@bistro.local"]
    bistro_cashier = users_by_email["cashier@bistro.local"]
    bistro_manager = users_by_email["manager@bistro.local"]
    aegean_waiter = users_by_email["waiter@aegean.local"]
    aegean_chef = users_by_email["chef@aegean.local"]
    aegean_cashier = users_by_email["cashier@aegean.local"]
    aegean_manager = users_by_email["manager@aegean.local"]

    async with seeded_isolated_db.tenant_session(bistro.id) as s_a:
        bistro_tables = (
            await s_a.execute(
                select(RestaurantTable).order_by(RestaurantTable.table_number.asc())
            )
        ).scalars().all()
        bistro_item = (
            await s_a.execute(
                select(MenuItem)
                .where(MenuItem.stock_qty >= 5, MenuItem.is_available.is_(True))
                .order_by(MenuItem.name.asc())
            )
        ).scalars().first()
        bistro_t5 = next(t for t in bistro_tables if t.table_number == 5)
        bistro_t6 = next(t for t in bistro_tables if t.table_number == 6)
        assert bistro_item is not None

    async with seeded_isolated_db.tenant_session(aegean.id) as s_b:
        aegean_t1 = (
            await s_b.execute(
                select(RestaurantTable).order_by(RestaurantTable.table_number.asc())
            )
        ).scalars().first()
        aegean_item = (
            await s_b.execute(
                select(MenuItem)
                .where(MenuItem.stock_qty >= 3, MenuItem.is_available.is_(True))
                .order_by(MenuItem.name.asc())
            )
        ).scalars().first()
        assert aegean_t1 is not None and aegean_item is not None

    redis = InMemoryRedis(healthy=True)
    menu_cfg, create_menu_app = load_service_modules(
        "menu-stock-service", "MenuStockServiceSettings"
    )
    order_cfg, create_order_app = load_service_modules("order-service", "OrderServiceSettings")
    billing_cfg, create_billing_app = load_service_modules(
        "billing-reports-service", "BillingReportsServiceSettings"
    )

    settings = menu_cfg(jwt_secret_key=TEST_JWT_SECRET, qr_token_secret_key=TEST_QR_SECRET)
    menu_app = create_menu_app(
        settings,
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
        tok = create_access_token(
            user_id=user.id, tenant_id=user.tenant_id, role=role, settings=settings
        )
        return {"Authorization": f"Bearer {tok}"}

    b_waiter_h = _hdrs(bistro_waiter, UserRole.WAITER)
    b_chef_h = _hdrs(bistro_chef, UserRole.CHEF)
    b_cashier_h = _hdrs(bistro_cashier, UserRole.CASHIER)
    b_mgr_h = _hdrs(bistro_manager, UserRole.MANAGER)
    a_waiter_h = _hdrs(aegean_waiter, UserRole.WAITER)
    a_chef_h = _hdrs(aegean_chef, UserRole.CHEF)
    a_cashier_h = _hdrs(aegean_cashier, UserRole.CASHIER)
    a_mgr_h = _hdrs(aegean_manager, UserRole.MANAGER)

    async with (
        AsyncClient(transport=ASGITransport(app=menu_app), base_url="http://menu") as menu_c,
        AsyncClient(transport=ASGITransport(app=order_app), base_url="http://order") as order_c,
        AsyncClient(
            transport=ASGITransport(app=billing_app), base_url="http://billing"
        ) as bill_c,
    ):
        # 1. Bistro Table 5: Waiter order + QR order
        w_order = await order_c.post(
            "/api/v1/orders",
            headers={**b_waiter_h, "Idempotency-Key": str(uuid4())},
            json={
                "table_id": str(bistro_t5.id),
                "items": [{"menu_item_id": str(bistro_item.id), "quantity": 1}],
            },
        )
        assert w_order.status_code == 201, w_order.text
        w_oid = w_order.json()["order_id"]

        qr_tok = (
            await menu_c.get(f"/api/v1/tables/{bistro_t5.id}/qr-token", headers=b_waiter_h)
        ).json()["qr_token"]
        q_order = await order_c.post(
            f"/api/v1/qr/{qr_tok}/orders",
            headers={"Idempotency-Key": str(uuid4())},
            json={"items": [{"menu_item_id": str(bistro_item.id), "quantity": 2}]},
        )
        assert q_order.status_code == 201, q_order.text
        q_oid = q_order.json()["order_id"]

        # Blocked close attempts write zero BILL_CLOSED rows
        assert (
            await bill_c.post(
                "/api/v1/bills/close",
                headers=b_cashier_h,
                json={"table_id": str(bistro_t5.id), "payment_method": "card"},
            )
        ).status_code == 409
        for non_cashier_h in (b_waiter_h, b_mgr_h):
            assert (
                await bill_c.post(
                    "/api/v1/bills/close",
                    headers=non_cashier_h,
                    json={"table_id": str(bistro_t5.id), "payment_method": "card"},
                )
            ).status_code == 403
        blocked_check = await menu_c.get(
            "/api/v1/audit-logs?action=BILL_CLOSED", headers=b_mgr_h
        )
        assert blocked_check.status_code == 200
        assert blocked_check.json()["total"] == 0

        # Mark both ready & close Bistro Table 5 (card)
        assert (
            await order_c.patch(f"/api/v1/orders/{w_oid}/ready", headers=b_chef_h)
        ).status_code == 200
        assert (
            await order_c.patch(f"/api/v1/orders/{q_oid}/ready", headers=b_chef_h)
        ).status_code == 200

        before_t5 = datetime.now(UTC)
        close_t5 = await bill_c.post(
            "/api/v1/bills/close",
            headers=b_cashier_h,
            json={"table_id": str(bistro_t5.id), "payment_method": "card"},
        )
        after_t5 = datetime.now(UTC)
        assert close_t5.status_code == 201, close_t5.text
        receipt_t5 = close_t5.json()

        # Duplicate close -> 409, zero extra audit row
        assert (
            await bill_c.post(
                "/api/v1/bills/close",
                headers=b_cashier_h,
                json={"table_id": str(bistro_t5.id), "payment_method": "card"},
            )
        ).status_code == 409

        # 2. Bistro Table 6 (cash)
        t6_order = await order_c.post(
            "/api/v1/orders",
            headers={**b_waiter_h, "Idempotency-Key": str(uuid4())},
            json={
                "table_id": str(bistro_t6.id),
                "items": [{"menu_item_id": str(bistro_item.id), "quantity": 1}],
            },
        )
        assert t6_order.status_code == 201
        assert (
            await order_c.patch(
                f"/api/v1/orders/{t6_order.json()['order_id']}/ready", headers=b_chef_h
            )
        ).status_code == 200
        close_t6 = await bill_c.post(
            "/api/v1/bills/close",
            headers=b_cashier_h,
            json={"table_id": str(bistro_t6.id), "payment_method": "cash"},
        )
        assert close_t6.status_code == 201
        receipt_t6 = close_t6.json()

        # 3. Aegean Table 1 (card)
        a_order = await order_c.post(
            "/api/v1/orders",
            headers={**a_waiter_h, "Idempotency-Key": str(uuid4())},
            json={
                "table_id": str(aegean_t1.id),
                "items": [{"menu_item_id": str(aegean_item.id), "quantity": 1}],
            },
        )
        assert a_order.status_code == 201
        assert (
            await order_c.patch(
                f"/api/v1/orders/{a_order.json()['order_id']}/ready", headers=a_chef_h
            )
        ).status_code == 200
        close_a = await bill_c.post(
            "/api/v1/bills/close",
            headers=a_cashier_h,
            json={"table_id": str(aegean_t1.id), "payment_method": "card"},
        )
        assert close_a.status_code == 201
        receipt_a = close_a.json()

        # 4. RBAC on GET /api/v1/audit-logs?action=BILL_CLOSED
        for non_mgr in (b_cashier_h, b_waiter_h, b_chef_h):
            assert (
                await menu_c.get("/api/v1/audit-logs?action=BILL_CLOSED", headers=non_mgr)
            ).status_code == 403

        # 5. Bistro JSON & CSV audit verification + strict RLS isolation
        b_json_res = await menu_c.get(
            "/api/v1/audit-logs?action=BILL_CLOSED&format=json", headers=b_mgr_h
        )
        assert b_json_res.status_code == 200
        assert b_json_res.headers.get("cache-control") == "no-store"
        b_items = b_json_res.json()["items"]
        assert b_json_res.json()["total"] == 2
        assert {it["entity_id"] for it in b_items} == {
            receipt_t5["bill_id"],
            receipt_t6["bill_id"],
        }

        t5_audit = next(it for it in b_items if it["entity_id"] == receipt_t5["bill_id"])
        assert t5_audit["action"] == AuditAction.BILL_CLOSED.value
        assert t5_audit["entity_type"] == "bill"
        assert t5_audit["user_id"] == str(bistro_cashier.id)
        assert t5_audit["tenant_id"] == str(bistro.id)
        t5_dt = datetime.fromisoformat(t5_audit["created_at"])
        assert before_t5 - timedelta(seconds=2) <= t5_dt <= after_t5 + timedelta(seconds=2)
        t5_meta = t5_audit["metadata"]
        assert t5_meta["grand_total"] == receipt_t5["grand_total"]
        assert Decimal(t5_meta["grand_total"]) == (
            Decimal(t5_meta["subtotal"]) + Decimal(t5_meta["tax_amount"])
        )
        assert t5_meta["payment_method"] == "card"
        assert t5_meta["table_id"] == str(bistro_t5.id)
        assert t5_meta["table_number"] == 5
        assert set(t5_meta["closed_order_ids"]) == {w_oid, q_oid}

        b_csv_res = await menu_c.get(
            "/api/v1/audit-logs?action=BILL_CLOSED&format=csv", headers=b_mgr_h
        )
        assert b_csv_res.status_code == 200
        assert b_csv_res.headers.get("cache-control") == "no-store"
        b_csv_rows = list(csv.DictReader(io.StringIO(b_csv_res.text)))
        assert len(b_csv_rows) == 2
        t5_csv = next(r for r in b_csv_rows if r["entity_id"] == receipt_t5["bill_id"])
        assert t5_csv["user_id"] == str(bistro_cashier.id)
        assert t5_csv["tenant_id"] == str(bistro.id)
        assert json.loads(t5_csv["metadata"])["grand_total"] == receipt_t5["grand_total"]

        # Aegean sees only Aegean's BILL_CLOSED row
        a_json_res = await menu_c.get(
            "/api/v1/audit-logs?action=BILL_CLOSED&format=json", headers=a_mgr_h
        )
        assert a_json_res.status_code == 200
        a_items = a_json_res.json()["items"]
        assert [it["entity_id"] for it in a_items] == [receipt_a["bill_id"]]
        assert a_items[0]["user_id"] == str(aegean_cashier.id)
        assert a_items[0]["tenant_id"] == str(aegean.id)
        assert a_items[0]["metadata"]["grand_total"] == receipt_a["grand_total"]

    # 6. Confirm directly in PostgreSQL under RLS session binding
    async with seeded_isolated_db.tenant_session(bistro.id) as db_bistro:
        db_bills = (await db_bistro.execute(select(Bill))).scalars().all()
        db_audits = (
            await db_bistro.execute(
                select(AuditLog).where(AuditLog.action == AuditAction.BILL_CLOSED.value)
            )
        ).scalars().all()
        assert len(db_bills) == 2
        assert len(db_audits) == 2
        bill_by_id = {b.id: b for b in db_bills}
        for row in db_audits:
            matched_bill = bill_by_id[row.entity_id]
            assert row.tenant_id == bistro.id
            assert row.user_id == bistro_cashier.id == matched_bill.cashier_user_id
            assert Decimal(row.metadata_["grand_total"]) == matched_bill.grand_total
            assert abs((row.created_at - matched_bill.closed_at).total_seconds()) <= 5.0


@pytest.mark.asyncio
async def test_live_tls_bill_closed_audit_log_captures_cashier_tenant_timestamp_and_total(
    live_tls_base_url: str,
) -> None:
    """Verify BILL_CLOSED audit log end-to-end against live Nginx TLS 1.3 Compose stack."""
    tls_ctx = _strict_tls13_context()
    api_base = f"{live_tls_base_url.rstrip('/')}/api/v1"
    password = os.getenv("SEED_DEFAULT_PASSWORD", DEFAULT_DEMO_PASSWORD)
    sessions_to_logout: list[tuple[str, str]] = []

    async with httpx.AsyncClient(verify=tls_ctx, timeout=15.0) as client:
        try:
            readies = [
                await client.get(f"{api_base}/{svc}/readyz")
                for svc in ("auth", "menu", "orders", "bills")
            ]
        except httpx.HTTPError as exc:
            pytest.skip(f"Live Nginx TLS stack unreachable at {live_tls_base_url}: {exc}")
        if any(r.status_code != 200 for r in readies):
            pytest.skip("Not all live services are ready for Day 19 BILL_CLOSED audit test.")

        async def _login(slug: str, email: str) -> dict[str, Any]:
            resp = await client.post(
                f"{api_base}/auth/login",
                json={"tenant_slug": slug, "email": email, "password": password},
            )
            assert resp.status_code == 200, f"Login failed for {email}: {resp.text}"
            body = dict(resp.json())
            sessions_to_logout.append((body["access_token"], body["refresh_token"]))
            return body

        try:
            waiter_s = await _login("bistro-istanbul", "waiter@bistro.local")
            chef_s = await _login("bistro-istanbul", "chef@bistro.local")
            cashier_s = await _login("bistro-istanbul", "cashier@bistro.local")
            mgr_s = await _login("bistro-istanbul", "manager@bistro.local")
            aegean_mgr_s = await _login("aegean-kitchen", "manager@aegean.local")

            waiter_h = {"Authorization": f"Bearer {waiter_s['access_token']}"}
            chef_h = {"Authorization": f"Bearer {chef_s['access_token']}"}
            cashier_h = {"Authorization": f"Bearer {cashier_s['access_token']}"}
            mgr_h = {"Authorization": f"Bearer {mgr_s['access_token']}"}
            aegean_mgr_h = {"Authorization": f"Bearer {aegean_mgr_s['access_token']}"}

            tables = (await client.get(f"{api_base}/tables", headers=waiter_h)).json()["items"]
            empty_tables = sorted(
                (t for t in tables if t["status"] == "empty"),
                key=lambda t: t["table_number"],
                reverse=True,
            )
            assert empty_tables, "No empty Bistro table available for Day 19 live audit test."
            target_table = empty_tables[0]

            menu_items = (
                await client.get(f"{api_base}/menu?available_only=true", headers=waiter_h)
            ).json()["items"]
            orderable = next(
                i for i in menu_items if not i["is_sold_out"] and i["stock_qty"] >= 2
            )

            order_res = await client.post(
                f"{api_base}/orders",
                headers={**waiter_h, "Idempotency-Key": str(uuid4())},
                json={
                    "table_id": target_table["id"],
                    "items": [{"menu_item_id": orderable["id"], "quantity": 1}],
                },
            )
            assert order_res.status_code == 201, order_res.text
            order_id = order_res.json()["order_id"]

            # Alt Flow A: closing while pending returns 409 and records no BILL_CLOSED for order
            blocked = await client.post(
                f"{api_base}/bills/close",
                headers=cashier_h,
                json={"table_id": target_table["id"], "payment_method": "card"},
            )
            assert blocked.status_code == 409
            today_str = datetime.now(UTC).date().isoformat()
            pre_audit = (
                await client.get(
                    f"{api_base}/audit-logs?action=BILL_CLOSED&from={today_str}&to={today_str}",
                    headers=mgr_h,
                )
            ).json()["items"]
            assert all(
                order_id not in row.get("metadata", {}).get("closed_order_ids", [])
                for row in pre_audit
            )

            # Mark order ready & close bill (table cleanly returns to empty)
            assert (
                await client.patch(f"{api_base}/orders/{order_id}/ready", headers=chef_h)
            ).status_code == 200

            before_close = datetime.now(UTC)
            close_res = await client.post(
                f"{api_base}/bills/close",
                headers=cashier_h,
                json={"table_id": target_table["id"], "payment_method": "card"},
            )
            after_close = datetime.now(UTC)
            assert close_res.status_code == 201, close_res.text
            receipt = close_res.json()
            bill_id = receipt["bill_id"]

            # Verify JSON & CSV BILL_CLOSED audit logs
            json_res = await client.get(
                f"{api_base}/audit-logs?action=BILL_CLOSED&from={today_str}&to={today_str}"
                "&format=json&limit=200",
                headers=mgr_h,
            )
            assert json_res.status_code == 200
            assert json_res.headers.get("cache-control") == "no-store"
            entry = next(
                row for row in json_res.json()["items"] if row["entity_id"] == bill_id
            )
            assert entry["action"] == "BILL_CLOSED"
            assert entry["entity_type"] == "bill"
            assert entry["user_id"] == cashier_s["user"]["id"]
            assert entry["tenant_id"] == cashier_s["user"]["tenant_id"]
            audit_dt = datetime.fromisoformat(entry["created_at"])
            assert before_close - timedelta(seconds=5) <= audit_dt <= after_close + timedelta(
                seconds=5
            )
            meta = entry["metadata"]
            assert meta["grand_total"] == receipt["grand_total"]
            assert meta["subtotal"] == receipt["subtotal"]
            assert meta["tax_amount"] == receipt["tax_amount"]
            assert meta["payment_method"] == "card"
            assert order_id in meta["closed_order_ids"]
            UUID(entry["id"])

            csv_res = await client.get(
                f"{api_base}/audit-logs?action=BILL_CLOSED&from={today_str}&to={today_str}"
                "&format=csv&limit=200",
                headers=mgr_h,
            )
            assert csv_res.status_code == 200
            assert csv_res.headers.get("cache-control") == "no-store"
            csv_row = next(
                r
                for r in csv.DictReader(io.StringIO(csv_res.text))
                if r["entity_id"] == bill_id
            )
            assert csv_row["user_id"] == cashier_s["user"]["id"]
            assert csv_row["tenant_id"] == cashier_s["user"]["tenant_id"]
            assert json.loads(csv_row["metadata"])["grand_total"] == receipt["grand_total"]

            # RBAC & cross-tenant isolation
            assert (
                await client.get(
                    f"{api_base}/audit-logs?action=BILL_CLOSED", headers=cashier_h
                )
            ).status_code == 403
            aegean_rows = (
                await client.get(
                    f"{api_base}/audit-logs?action=BILL_CLOSED&limit=200",
                    headers=aegean_mgr_h,
                )
            ).json()["items"]
            assert all(row["entity_id"] != bill_id for row in aegean_rows)
        finally:
            for access_tok, refresh_tok in sessions_to_logout:
                await client.post(
                    f"{api_base}/auth/logout",
                    headers={"Authorization": f"Bearer {access_tok}"},
                    json={"refresh_token": refresh_tok},
                )
