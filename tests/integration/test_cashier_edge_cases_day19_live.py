"""Day 19 live integration test: Cashier Portal edge cases over Nginx TLS 1.3.

Verifies the Day 19 Cashier Portal edge cases end-to-end against the live Docker Compose stack:
1. Multiple orders from mixed sources (Waiter `delivered` + Customer QR `ready`) merged onto
   a single table check with exact `Decimal` (`ROUND_HALF_UP`) subtotal, tax, and grand total.
2. Partial ready orders blocking close (Scenario 2 Alt Flow A): when ready/delivered orders
   coexist with a `preparing` or `pending` order, `GET /api/v1/bills/active` and
   `GET /api/v1/bills/table/{table_id}` report `can_close=False` with exact `blocking_orders`,
   and `POST /api/v1/bills/close` returns `409 Conflict` with zero mutation.
3. Transitioning/cancelling the final blocking order unblocks the table immediately
   (`can_close=True`), excluding cancelled items while keeping Waiter + QR orders merged on
   Bill #1 (`cash`).
4. Consecutive seating on the SAME table creates Bill #2 (`card`) without leaking Bill #1's
   already-paid orders into the new preview.
5. Closed bill history (`GET /api/v1/bills/history`) & detail (`GET /api/v1/bills/{bill_id}`):
   - `Cache-Control: no-store` on both endpoints
   - Reverse-chronological order (`Bill #2` before `Bill #1`), `limit`/`offset` pagination,
     UTC `from`/`to` date filtering, and `400` validation on bad ranges
   - RBAC (`403` for Waiter and Chef) and strict RLS cross-tenant isolation (`404` for Tenant B)
"""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from urllib.parse import urlparse
from uuid import uuid4

import httpx
import pytest

TWO_PLACES = Decimal("0.01")


def _quantize(value: Decimal) -> Decimal:
    return value.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def _format_money(value: Decimal) -> str:
    return f"{_quantize(value):.2f}"


@pytest.mark.asyncio
async def test_day19_cashier_merged_checks_partial_ready_blocking_and_bill_history_live(
    live_tls_base_url: str,
) -> None:
    parsed = urlparse(live_tls_base_url)
    if parsed.scheme != "https" or not parsed.netloc:
        pytest.skip(f"LIVE_TLS_BASE_URL must be HTTPS, got {live_tls_base_url!r}")
    password = os.getenv("SEED_DEFAULT_PASSWORD", "DemoPass123!")

    async with httpx.AsyncClient(verify=False, timeout=15.0) as client:
        try:
            gw = await client.get(f"{live_tls_base_url}/healthz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live Nginx gateway not reachable at {live_tls_base_url}: {exc}")
        assert gw.status_code == 200

        # 1. Authenticate Tenant A (waiter, chef, cashier, manager) + Tenant B (cashier)
        tokens: dict[str, str] = {}
        for key, slug, email in (
            ("waiter", "bistro-istanbul", "waiter@bistro.local"),
            ("chef", "bistro-istanbul", "chef@bistro.local"),
            ("cashier", "bistro-istanbul", "cashier@bistro.local"),
            ("manager", "bistro-istanbul", "manager@bistro.local"),
            ("tenant_b_cashier", "aegean-kitchen", "cashier@aegean.local"),
        ):
            res = await client.post(
                f"{live_tls_base_url}/api/v1/auth/login",
                json={"tenant_slug": slug, "email": email, "password": password},
            )
            assert res.status_code == 200, f"Login failed for {email}: {res.status_code} {res.text}"
            tokens[key] = res.json()["access_token"]

        headers = {k: {"Authorization": f"Bearer {tok}"} for k, tok in tokens.items()}

        # 2. Pick a currently empty seeded table with zero open bills (preserves seeded count)
        tables_res = await client.get(
            f"{live_tls_base_url}/api/v1/tables",
            headers=headers["waiter"],
        )
        assert tables_res.status_code == 200, tables_res.text
        init_active = await client.get(
            f"{live_tls_base_url}/api/v1/bills/active",
            headers=headers["cashier"],
        )
        assert init_active.status_code == 200
        assert init_active.headers.get("cache-control") == "no-store"
        busy_table_ids = {row["table_id"] for row in init_active.json()["tables"]}
        candidate_tables = [
            t
            for t in tables_res.json()["items"]
            if t["status"] == "empty" and t["id"] not in busy_table_ids
        ]
        assert candidate_tables, "Expected at least one empty seeded table for Day 19 test"
        table = candidate_tables[-1]
        table_id = table["id"]
        table_number = int(table["table_number"])

        qr_path = table.get("qr_path")
        if isinstance(qr_path, str) and qr_path.startswith("/qr/"):
            qr_token = qr_path.removeprefix("/qr/")
        else:
            qr_res = await client.get(
                f"{live_tls_base_url}/api/v1/tables/{table_id}/qr-token",
                headers=headers["waiter"],
            )
            assert qr_res.status_code == 200, qr_res.text
            qr_token = qr_res.json()["qr_token"]

        # 3. Pick 2 in-stock menu items (stock_qty >= 6)
        menu_res = await client.get(f"{live_tls_base_url}/api/v1/menu", headers=headers["waiter"])
        assert menu_res.status_code == 200, menu_res.text
        in_stock = [
            item
            for item in menu_res.json()["items"]
            if item.get("is_available") and int(item.get("stock_qty", 0)) >= 6
        ]
        assert len(in_stock) >= 2, "Expected at least 2 seeded in-stock items with stock_qty >= 6"
        item_a, item_b = in_stock[0], in_stock[1]
        price_a = Decimal(str(item_a["price"]))
        price_b = Decimal(str(item_b["price"]))
        tax_rate = Decimal("0.10")

        # 4. Seating #1: Place Waiter Order #1, Customer QR Order #2, and Waiter Order #3
        order_1_res = await client.post(
            f"{live_tls_base_url}/api/v1/orders",
            headers={**headers["waiter"], "Idempotency-Key": str(uuid4())},
            json={
                "table_id": table_id,
                "items": [
                    {"menu_item_id": item_a["id"], "quantity": 2, "notes": "Waiter round 1"},
                    {"menu_item_id": item_b["id"], "quantity": 1},
                ],
            },
        )
        assert order_1_res.status_code == 201, order_1_res.text
        order_1_id = order_1_res.json()["order_id"]

        order_2_res = await client.post(
            f"{live_tls_base_url}/api/v1/qr/{qr_token}/orders",
            headers={"Idempotency-Key": str(uuid4())},
            json={
                "items": [
                    {"menu_item_id": item_a["id"], "quantity": 1, "notes": "QR round 2"},
                ],
            },
        )
        assert order_2_res.status_code == 201, order_2_res.text
        assert order_2_res.json()["source"] == "qr"
        order_2_id = order_2_res.json()["order_id"]

        order_3_res = await client.post(
            f"{live_tls_base_url}/api/v1/orders",
            headers={**headers["waiter"], "Idempotency-Key": str(uuid4())},
            json={
                "table_id": table_id,
                "items": [
                    {"menu_item_id": item_b["id"], "quantity": 1, "notes": "Late add-on"},
                ],
            },
        )
        assert order_3_res.status_code == 201, order_3_res.text
        order_3_id = order_3_res.json()["order_id"]

        # 5. Advance Order #1 -> ready -> delivered, Order #2 -> ready, Order #3 -> preparing
        ready_1 = await client.patch(
            f"{live_tls_base_url}/api/v1/orders/{order_1_id}/ready",
            headers=headers["chef"],
        )
        assert ready_1.status_code == 200, ready_1.text
        delivered_1 = await client.patch(
            f"{live_tls_base_url}/api/v1/orders/{order_1_id}/delivered",
            headers=headers["waiter"],
        )
        assert delivered_1.status_code == 200, delivered_1.text
        assert delivered_1.json()["status"] == "delivered"

        ready_2 = await client.patch(
            f"{live_tls_base_url}/api/v1/orders/{order_2_id}/ready",
            headers=headers["chef"],
        )
        assert ready_2.status_code == 200, ready_2.text

        prep_3 = await client.patch(
            f"{live_tls_base_url}/api/v1/orders/{order_3_id}/preparing",
            headers=headers["chef"],
        )
        assert prep_3.status_code == 200, prep_3.text
        assert prep_3.json()["status"] == "preparing"

        # 6. Verify merged 3-order preview is blocked by Order #3 (preparing)
        sub_all_3 = _quantize(price_a * 3 + price_b * 2)
        tax_all_3 = _quantize(sub_all_3 * tax_rate)
        grand_all_3 = _quantize(sub_all_3 + tax_all_3)

        active_blocked = await client.get(
            f"{live_tls_base_url}/api/v1/bills/active",
            headers=headers["cashier"],
        )
        assert active_blocked.status_code == 200
        blocked_row = next(r for r in active_blocked.json()["tables"] if r["table_id"] == table_id)
        assert blocked_row["table_number"] == table_number
        assert blocked_row["open_order_count"] == 3
        assert blocked_row["unready_order_count"] == 1
        assert blocked_row["can_close"] is False
        assert blocked_row["subtotal"] == _format_money(sub_all_3)
        assert blocked_row["tax_amount"] == _format_money(tax_all_3)
        assert blocked_row["grand_total"] == _format_money(grand_all_3)

        preview_blocked_res = await client.get(
            f"{live_tls_base_url}/api/v1/bills/table/{table_id}",
            headers=headers["cashier"],
        )
        assert preview_blocked_res.status_code == 200
        assert preview_blocked_res.headers.get("cache-control") == "no-store"
        preview_blocked = preview_blocked_res.json()
        assert preview_blocked["can_close"] is False
        assert len(preview_blocked["blocking_orders"]) == 1
        assert preview_blocked["blocking_orders"][0]["order_id"] == order_3_id
        assert preview_blocked["blocking_orders"][0]["status"] == "preparing"
        qty_by_item = {i["menu_item_id"]: i["quantity"] for i in preview_blocked["items"]}
        assert qty_by_item[item_a["id"]] == 3
        assert qty_by_item[item_b["id"]] == 2

        # Attempt Close Bill -> 409 Conflict with zero mutation
        close_blocked = await client.post(
            f"{live_tls_base_url}/api/v1/bills/close",
            headers=headers["cashier"],
            json={"table_id": table_id, "payment_method": "cash"},
        )
        assert close_blocked.status_code == 409, close_blocked.text
        blocked_body = close_blocked.json()
        assert blocked_body["blocking_order_ids"] == [order_3_id]
        assert blocked_body["blocking_orders"][0]["status"] == "preparing"

        # Waiter cannot close bill either (403 RBAC)
        waiter_close = await client.post(
            f"{live_tls_base_url}/api/v1/bills/close",
            headers=headers["waiter"],
            json={"table_id": table_id, "payment_method": "cash"},
        )
        assert waiter_close.status_code == 403

        # 7. Cancel blocking Order #3 -> table unblocks while Waiter #1 + QR #2 stay merged
        cancel_3 = await client.patch(
            f"{live_tls_base_url}/api/v1/orders/{order_3_id}/cancel",
            headers=headers["waiter"],
            json={"reason": "Customer cancelled late add-on"},
        )
        assert cancel_3.status_code == 200, cancel_3.text

        sub_bill_1 = _quantize(price_a * 3 + price_b * 1)
        tax_bill_1 = _quantize(sub_bill_1 * tax_rate)
        grand_bill_1 = _quantize(sub_bill_1 + tax_bill_1)

        preview_ready = (
            await client.get(
                f"{live_tls_base_url}/api/v1/bills/table/{table_id}",
                headers=headers["cashier"],
            )
        ).json()
        assert preview_ready["can_close"] is True
        assert preview_ready["blocking_orders"] == []
        assert preview_ready["subtotal"] == _format_money(sub_bill_1)
        assert preview_ready["tax_amount"] == _format_money(tax_bill_1)
        assert preview_ready["grand_total"] == _format_money(grand_bill_1)
        merged_qty_1 = {i["menu_item_id"]: i["quantity"] for i in preview_ready["items"]}
        assert merged_qty_1[item_a["id"]] == 3
        assert merged_qty_1[item_b["id"]] == 1

        # 8. Close Bill #1 (cash) -> 201 Created, table resets to empty
        close_1_res = await client.post(
            f"{live_tls_base_url}/api/v1/bills/close",
            headers=headers["cashier"],
            json={"table_id": table_id, "payment_method": "cash"},
        )
        assert close_1_res.status_code == 201, close_1_res.text
        bill_1 = close_1_res.json()
        bill_1_id = bill_1["bill_id"]
        assert bill_1["table_id"] == table_id
        assert bill_1["table_number"] == table_number
        assert bill_1["payment_method"] == "cash"
        assert bill_1["subtotal"] == _format_money(sub_bill_1)
        assert bill_1["tax_amount"] == _format_money(tax_bill_1)
        assert bill_1["grand_total"] == _format_money(grand_bill_1)
        assert set(bill_1["closed_order_ids"]) == {order_1_id, order_2_id}

        # Second close attempt on now-empty table -> 409 Conflict
        close_empty = await client.post(
            f"{live_tls_base_url}/api/v1/bills/close",
            headers=headers["cashier"],
            json={"table_id": table_id, "payment_method": "cash"},
        )
        assert close_empty.status_code == 409

        # 9. Consecutive Seating #2 on the SAME table -> Bill #1's paid orders must NOT leak
        order_4_res = await client.post(
            f"{live_tls_base_url}/api/v1/orders",
            headers={**headers["waiter"], "Idempotency-Key": str(uuid4())},
            json={
                "table_id": table_id,
                "items": [{"menu_item_id": item_b["id"], "quantity": 1}],
            },
        )
        assert order_4_res.status_code == 201, order_4_res.text
        order_4_id = order_4_res.json()["order_id"]

        ready_4 = await client.patch(
            f"{live_tls_base_url}/api/v1/orders/{order_4_id}/ready",
            headers=headers["chef"],
        )
        assert ready_4.status_code == 200, ready_4.text

        sub_bill_2 = _quantize(price_b * 1)
        tax_bill_2 = _quantize(sub_bill_2 * tax_rate)
        grand_bill_2 = _quantize(sub_bill_2 + tax_bill_2)

        preview_seating_2 = (
            await client.get(
                f"{live_tls_base_url}/api/v1/bills/table/{table_id}",
                headers=headers["cashier"],
            )
        ).json()
        assert preview_seating_2["can_close"] is True
        assert preview_seating_2["subtotal"] == _format_money(sub_bill_2)
        assert preview_seating_2["grand_total"] == _format_money(grand_bill_2)
        assert len(preview_seating_2["items"]) == 1
        assert preview_seating_2["items"][0]["menu_item_id"] == item_b["id"]
        assert preview_seating_2["items"][0]["quantity"] == 1

        # Ensure Bill #2 closes in a later whole second because billing-reports-service
        # truncates `closed_at` via `.replace(microsecond=0)`.
        await asyncio.sleep(1.05)
        close_2_res = await client.post(
            f"{live_tls_base_url}/api/v1/bills/close",
            headers=headers["cashier"],
            json={"table_id": table_id, "payment_method": "card"},
        )
        assert close_2_res.status_code == 201, close_2_res.text
        bill_2 = close_2_res.json()
        bill_2_id = bill_2["bill_id"]
        assert bill_2["payment_method"] == "card"
        assert bill_2["grand_total"] == _format_money(grand_bill_2)
        assert bill_2["closed_order_ids"] == [order_4_id]

        # 10. Verify Closed Bill History ordering, pagination, UTC date filters, & no-store header
        history_res = await client.get(
            f"{live_tls_base_url}/api/v1/bills/history?limit=20&offset=0",
            headers=headers["cashier"],
        )
        assert history_res.status_code == 200, history_res.text
        assert history_res.headers.get("cache-control") == "no-store"
        history_body = history_res.json()
        assert history_body["total"] >= 2
        history_ids = [item["bill_id"] for item in history_body["items"]]
        assert bill_1_id in history_ids
        assert bill_2_id in history_ids
        assert history_ids.index(bill_2_id) < history_ids.index(bill_1_id)

        # Pagination: limit=1&offset=0 vs limit=1&offset=1 return distinct bills with same total
        page_0 = (
            await client.get(
                f"{live_tls_base_url}/api/v1/bills/history?limit=1&offset=0",
                headers=headers["cashier"],
            )
        ).json()
        page_1 = (
            await client.get(
                f"{live_tls_base_url}/api/v1/bills/history?limit=1&offset=1",
                headers=headers["cashier"],
            )
        ).json()
        assert page_0["total"] == page_1["total"] == history_body["total"]
        assert len(page_0["items"]) == 1
        assert len(page_1["items"]) == 1
        assert page_0["items"][0]["bill_id"] != page_1["items"][0]["bill_id"]

        # UTC date filters: today includes both bills; distant past returns 0; bad range returns 400
        today_utc = datetime.now(UTC).date().isoformat()
        today_res = await client.get(
            f"{live_tls_base_url}/api/v1/bills/history?from={today_utc}&to={today_utc}",
            headers=headers["cashier"],
        )
        assert today_res.status_code == 200
        today_ids = {item["bill_id"] for item in today_res.json()["items"]}
        assert {bill_1_id, bill_2_id}.issubset(today_ids)

        past_res = await client.get(
            f"{live_tls_base_url}/api/v1/bills/history?from=2020-01-01&to=2020-01-02",
            headers=headers["cashier"],
        )
        assert past_res.status_code == 200
        assert past_res.json() == {"total": 0, "items": []}

        bad_range = await client.get(
            f"{live_tls_base_url}/api/v1/bills/history?from=2026-12-22&to=2026-12-21",
            headers=headers["cashier"],
        )
        assert bad_range.status_code == 400

        bad_format = await client.get(
            f"{live_tls_base_url}/api/v1/bills/history?from=not-a-date",
            headers=headers["cashier"],
        )
        assert bad_format.status_code == 400

        # 11. Closed bill receipt detail (`GET /api/v1/bills/{bill_id}`) + Cache-Control: no-store
        detail_1_res = await client.get(
            f"{live_tls_base_url}/api/v1/bills/{bill_1_id}",
            headers=headers["cashier"],
        )
        assert detail_1_res.status_code == 200, detail_1_res.text
        assert detail_1_res.headers.get("cache-control") == "no-store"
        detail_1 = detail_1_res.json()
        assert detail_1["bill_id"] == bill_1_id
        assert detail_1["grand_total"] == _format_money(grand_bill_1)
        assert set(detail_1["closed_order_ids"]) == {order_1_id, order_2_id}

        # Manager also allowed to read closed bill history & receipt detail
        mgr_detail = await client.get(
            f"{live_tls_base_url}/api/v1/bills/{bill_2_id}",
            headers=headers["manager"],
        )
        assert mgr_detail.status_code == 200
        assert mgr_detail.headers.get("cache-control") == "no-store"
        assert mgr_detail.json()["bill_id"] == bill_2_id

        # 12. RBAC enforcement (Waiter & Chef -> 403) and Cross-Tenant isolation (Tenant B -> 404)
        for denied_role in ("waiter", "chef"):
            denied_hist = await client.get(
                f"{live_tls_base_url}/api/v1/bills/history",
                headers=headers[denied_role],
            )
            assert denied_hist.status_code == 403
            denied_detail = await client.get(
                f"{live_tls_base_url}/api/v1/bills/{bill_1_id}",
                headers=headers[denied_role],
            )
            assert denied_detail.status_code == 403

        tb_hist = await client.get(
            f"{live_tls_base_url}/api/v1/bills/history",
            headers=headers["tenant_b_cashier"],
        )
        assert tb_hist.status_code == 200
        tb_hist_ids = {item["bill_id"] for item in tb_hist.json()["items"]}
        assert bill_1_id not in tb_hist_ids
        assert bill_2_id not in tb_hist_ids

        tb_detail = await client.get(
            f"{live_tls_base_url}/api/v1/bills/{bill_1_id}",
            headers=headers["tenant_b_cashier"],
        )
        assert tb_detail.status_code == 404
