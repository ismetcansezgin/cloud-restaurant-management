"""Day 16 live integration test: Waiter totals appear immediately in Cashier pending-bills view.

Exercises the live stack behind Nginx TLS 1.3 (`https://localhost` / `wss://localhost/ws`):
- Waiter submits an order (`POST /api/v1/orders` with `Idempotency-Key`)
- Cashier's live WSS (`table_status_changed`) arrives in `< 1 s`, and immediate
  `GET /api/v1/bills/active` + `GET /api/v1/bills/table/{table_id}` (`Cache-Control: no-store`)
  reflect the exact `Decimal` (`ROUND_HALF_UP`) subtotal, tax, and grand total
- Waiter double-tap with the same `Idempotency-Key` (`NFR-8`) never duplicates Cashier totals
- Sold-out `400` order rejection (`FR-6`) leaves Cashier pending totals untouched
- Second order merges item quantities immediately; cancelling it reverts totals immediately
- Chef marking Ready flips `can_close=True` while preserving totals; Tenant B Cashier sees zero leak
- Cashier closing bill removes the table from `/api/v1/bills/active` immediately
"""

from __future__ import annotations

import asyncio
import json
import os
import ssl
import time
from collections.abc import Callable
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

import httpx
import pytest
import websockets

TWO_PLACES = Decimal("0.01")


def _quantize(value: Decimal) -> Decimal:
    return value.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def _format_money(value: Decimal) -> str:
    return f"{_quantize(value):.2f}"


def _build_tls13_ssl_context() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.maximum_version = ssl.TLSVersion.TLSv1_3
    return ctx


async def _wait_for_ws_event(
    ws: Any,
    *,
    predicate: Callable[[dict[str, Any]], bool],
    timeout_seconds: float = 5.0,
) -> tuple[dict[str, Any], float]:
    started = time.perf_counter()
    deadline = started + timeout_seconds
    seen: list[dict[str, Any]] = []
    while True:
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            raise AssertionError(
                f"Timed out after {timeout_seconds}s waiting for WS event; saw {seen!r}"
            )
        raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
        data = json.loads(raw)
        seen.append(data)
        if predicate(data):
            return data, (time.perf_counter() - started) * 1000.0


@pytest.mark.asyncio
async def test_day16_waiter_order_totals_appear_immediately_in_cashier_pending_bills_live(
    live_tls_base_url: str,
) -> None:
    parsed = urlparse(live_tls_base_url)
    if parsed.scheme != "https" or not parsed.netloc:
        pytest.skip(f"LIVE_TLS_BASE_URL must be HTTPS, got {live_tls_base_url!r}")
    wss_base = f"wss://{parsed.netloc}"
    password = os.getenv("SEED_DEFAULT_PASSWORD", "DemoPass123!")
    ssl_ctx = _build_tls13_ssl_context()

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

        # 2. Pick a currently empty seeded table with zero open bills (avoids altering seeded count)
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
        if candidate_tables:
            table = candidate_tables[-1]
        else:
            existing_numbers = {int(t["table_number"]) for t in tables_res.json()["items"]}
            fresh_num = max(existing_numbers | {700}) + 1
            create_table_res = await client.post(
                f"{live_tls_base_url}/api/v1/tables",
                headers=headers["manager"],
                json={"table_number": fresh_num, "name": f"Day16 Check {fresh_num}", "capacity": 4},
            )
            assert create_table_res.status_code == 201, create_table_res.text
            table = create_table_res.json()
        table_id = table["id"]
        table_number = int(table["table_number"])

        # 3. Pick 2 in-stock menu items (stock >= 5) and 1 sold-out item (stock == 0)
        menu_res = await client.get(f"{live_tls_base_url}/api/v1/menu", headers=headers["waiter"])
        assert menu_res.status_code == 200, menu_res.text
        menu_items = menu_res.json()["items"]
        in_stock = [
            item
            for item in menu_items
            if item.get("is_available") and int(item.get("stock_qty", 0)) >= 5
        ]
        assert len(in_stock) >= 2, "Expected at least 2 seeded in-stock items with stock_qty >= 5"
        item_a, item_b = in_stock[0], in_stock[1]
        sold_out_items = [
            item
            for item in menu_items
            if item.get("is_sold_out") or int(item.get("stock_qty", 0)) == 0
        ]
        assert sold_out_items, "Expected at least 1 seeded sold-out menu item"
        sold_out_item = sold_out_items[0]

        price_a = Decimal(str(item_a["price"]))
        price_b = Decimal(str(item_b["price"]))
        tax_rate = Decimal("0.10")

        # Confirm target table is not in Cashier pending bills initially
        assert all(row["table_id"] != table_id for row in init_active.json()["tables"])

        # 4. Connect Cashier WebSocket, submit Waiter Order #1, verify immediate totals (< 1s)
        ws_url = f"{wss_base}/ws?token={tokens['cashier']}&channels=tables,kds"
        async with websockets.connect(ws_url, ssl=ssl_ctx, open_timeout=10) as cashier_ws:
            hello = json.loads(await asyncio.wait_for(cashier_ws.recv(), timeout=5.0))
            assert hello["type"] == "connected"

            idem_key_1 = str(uuid4())
            order_1_payload = {
                "table_id": table_id,
                "items": [
                    {"menu_item_id": item_a["id"], "quantity": 2, "notes": "Medium spicy"},
                    {"menu_item_id": item_b["id"], "quantity": 1},
                ],
            }
            submit_started = time.perf_counter()
            order_1_res = await client.post(
                f"{live_tls_base_url}/api/v1/orders",
                headers={**headers["waiter"], "Idempotency-Key": idem_key_1},
                json=order_1_payload,
            )
            assert order_1_res.status_code == 201, order_1_res.text
            order_1_id = order_1_res.json()["order_id"]

            # Cashier WSS receives table_status_changed (< 1s)
            ws_evt, ws_latency_ms = await _wait_for_ws_event(
                cashier_ws,
                predicate=lambda e: (
                    e.get("event") == "table_status_changed"
                    and e.get("table_id") == table_id
                    and e.get("status") == "awaiting_order"
                ),
            )
            assert ws_evt["table_number"] == table_number
            assert ws_latency_ms < 1000.0, f"Cashier WS update exceeded 1s: {ws_latency_ms:.1f}ms"

            # Immediately fetch Cashier pending bills (zero delay)
            active_1_res = await client.get(
                f"{live_tls_base_url}/api/v1/bills/active",
                headers=headers["cashier"],
            )
            total_visibility_ms = (time.perf_counter() - submit_started) * 1000.0
            assert active_1_res.status_code == 200
            assert active_1_res.headers.get("cache-control") == "no-store"
            assert total_visibility_ms < 2000.0

            expected_sub_1 = _quantize(price_a * 2 + price_b * 1)
            expected_tax_1 = _quantize(expected_sub_1 * tax_rate)
            expected_grand_1 = _quantize(expected_sub_1 + expected_tax_1)

            matching_rows = [
                row for row in active_1_res.json()["tables"] if row["table_id"] == table_id
            ]
            assert len(matching_rows) == 1, f"Table {table_id} missing from /bills/active"
            row_1 = matching_rows[0]
            assert row_1["table_number"] == table_number
            assert row_1["table_status"] == "awaiting_order"
            assert row_1["open_order_count"] == 1
            assert row_1["unready_order_count"] == 1
            assert row_1["subtotal"] == _format_money(expected_sub_1)
            assert row_1["tax_amount"] == _format_money(expected_tax_1)
            assert row_1["grand_total"] == _format_money(expected_grand_1)
            assert row_1["can_close"] is False

            # Preview matches active summary to the cent for both Cashier and Waiter
            preview_1_res = await client.get(
                f"{live_tls_base_url}/api/v1/bills/table/{table_id}",
                headers=headers["cashier"],
            )
            assert preview_1_res.status_code == 200
            assert preview_1_res.headers.get("cache-control") == "no-store"
            preview_1 = preview_1_res.json()
            assert preview_1["grand_total"] == row_1["grand_total"]
            assert preview_1["subtotal"] == row_1["subtotal"]
            assert len(preview_1["blocking_orders"]) == 1
            assert preview_1["blocking_orders"][0]["order_id"] == order_1_id

            # 5. Double-tap replay with identical Idempotency-Key must NOT duplicate Cashier totals
            replay_res = await client.post(
                f"{live_tls_base_url}/api/v1/orders",
                headers={**headers["waiter"], "Idempotency-Key": idem_key_1},
                json=order_1_payload,
            )
            assert replay_res.status_code == 201
            assert replay_res.json()["order_id"] == order_1_id

            active_after_replay = await client.get(
                f"{live_tls_base_url}/api/v1/bills/active",
                headers=headers["cashier"],
            )
            replay_row = next(
                r for r in active_after_replay.json()["tables"] if r["table_id"] == table_id
            )
            assert replay_row["open_order_count"] == 1
            assert replay_row["grand_total"] == _format_money(expected_grand_1)

            # 6. Sold-out 400 order rejection must NOT alter Cashier pending totals
            sold_out_res = await client.post(
                f"{live_tls_base_url}/api/v1/orders",
                headers={**headers["waiter"], "Idempotency-Key": str(uuid4())},
                json={
                    "table_id": table_id,
                    "items": [{"menu_item_id": sold_out_item["id"], "quantity": 1}],
                },
            )
            assert sold_out_res.status_code == 400
            assert sold_out_res.json()["detail"] == "This item is currently sold out"

            active_after_sold_out = await client.get(
                f"{live_tls_base_url}/api/v1/bills/active",
                headers=headers["cashier"],
            )
            sold_out_row = next(
                r for r in active_after_sold_out.json()["tables"] if r["table_id"] == table_id
            )
            assert sold_out_row["open_order_count"] == 1
            assert sold_out_row["grand_total"] == _format_money(expected_grand_1)

            # 7. Second order accumulates immediately and merges repeated item_a quantities
            order_2_res = await client.post(
                f"{live_tls_base_url}/api/v1/orders",
                headers={**headers["waiter"], "Idempotency-Key": str(uuid4())},
                json={
                    "table_id": table_id,
                    "items": [{"menu_item_id": item_a["id"], "quantity": 1}],
                },
            )
            assert order_2_res.status_code == 201, order_2_res.text
            order_2_id = order_2_res.json()["order_id"]

            expected_sub_2 = _quantize(price_a * 3 + price_b * 1)
            expected_tax_2 = _quantize(expected_sub_2 * tax_rate)
            expected_grand_2 = _quantize(expected_sub_2 + expected_tax_2)

            active_2 = await client.get(
                f"{live_tls_base_url}/api/v1/bills/active",
                headers=headers["cashier"],
            )
            row_2 = next(r for r in active_2.json()["tables"] if r["table_id"] == table_id)
            assert row_2["open_order_count"] == 2
            assert row_2["unready_order_count"] == 2
            assert row_2["subtotal"] == _format_money(expected_sub_2)
            assert row_2["tax_amount"] == _format_money(expected_tax_2)
            assert row_2["grand_total"] == _format_money(expected_grand_2)

            preview_2 = (
                await client.get(
                    f"{live_tls_base_url}/api/v1/bills/table/{table_id}",
                    headers=headers["cashier"],
                )
            ).json()
            item_a_line = next(i for i in preview_2["items"] if i["menu_item_id"] == item_a["id"])
            assert item_a_line["quantity"] == 3

            # 8. Cancelling Order #2 reverts Cashier totals to Order #1 immediately
            cancel_2_res = await client.patch(
                f"{live_tls_base_url}/api/v1/orders/{order_2_id}/cancel",
                headers=headers["waiter"],
                json={"reason": "Customer changed mind"},
            )
            assert cancel_2_res.status_code == 200, cancel_2_res.text

            active_after_cancel = await client.get(
                f"{live_tls_base_url}/api/v1/bills/active",
                headers=headers["cashier"],
            )
            row_after_cancel = next(
                r for r in active_after_cancel.json()["tables"] if r["table_id"] == table_id
            )
            assert row_after_cancel["open_order_count"] == 1
            assert row_after_cancel["grand_total"] == _format_money(expected_grand_1)

            # 9. Chef marks Order #1 Ready -> same total, now can_close=True
            ready_1_res = await client.patch(
                f"{live_tls_base_url}/api/v1/orders/{order_1_id}/ready",
                headers=headers["chef"],
            )
            assert ready_1_res.status_code == 200, ready_1_res.text

            active_ready = await client.get(
                f"{live_tls_base_url}/api/v1/bills/active",
                headers=headers["cashier"],
            )
            row_ready = next(r for r in active_ready.json()["tables"] if r["table_id"] == table_id)
            assert row_ready["grand_total"] == _format_money(expected_grand_1)
            assert row_ready["unready_order_count"] == 0
            assert row_ready["can_close"] is True

            # 10. Tenant B Cashier sees zero leakage of Tenant A's pending bill
            tenant_b_active = await client.get(
                f"{live_tls_base_url}/api/v1/bills/active",
                headers=headers["tenant_b_cashier"],
            )
            assert tenant_b_active.status_code == 200
            assert all(r["table_id"] != table_id for r in tenant_b_active.json()["tables"])

            # 11. Cashier closes bill -> table immediately leaves pending bills
            close_res = await client.post(
                f"{live_tls_base_url}/api/v1/bills/close",
                headers=headers["cashier"],
                json={"table_id": table_id, "payment_method": "card"},
            )
            assert close_res.status_code == 201, close_res.text
            assert close_res.json()["grand_total"] == _format_money(expected_grand_1)

            final_active = await client.get(
                f"{live_tls_base_url}/api/v1/bills/active",
                headers=headers["cashier"],
            )
            assert all(r["table_id"] != table_id for r in final_active.json()["tables"])

            final_preview = await client.get(
                f"{live_tls_base_url}/api/v1/bills/table/{table_id}",
                headers=headers["cashier"],
            )
            assert final_preview.status_code == 200
            assert final_preview.json()["grand_total"] == "0.00"
            assert final_preview.json()["can_close"] is False
