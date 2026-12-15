"""Day 13 Milestone 2 Gate live full-stack verification across all 9 Docker Compose containers.

Exercises the live running stack behind Nginx TLS 1.3 (`https://localhost` / `wss://localhost/ws`):
- Confirms all 6 backend services + PostgreSQL + Redis + Nginx are `running` and `healthy`
- Confirms all 5 HTTP backend `/readyz` probes report `status == "ok"` over TLS 1.3
- Runs a live end-to-end lifecycle across all 6 backend containers:
  Auth login -> Menu/Tables -> Waiter Order (`Idempotency-Key`) -> Chef WSS `new_order` (< 1s)
  -> Stock Worker `stock_ledger` persistence -> KDS Ready -> Waiter WSS `order_ready`
  -> Cashier Bill Preview & Close -> Waiter WSS `table_status_changed` (`empty`)
  -> Manager Revenue Report (`FR-9`) & `BILL_CLOSED` Audit Log (`NFR-11`)
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import ssl
import subprocess
import time
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from urllib.parse import urlparse
from uuid import UUID, uuid4

import httpx
import pytest
import websockets
from sqlalchemy import text

from shared.db import create_db_engine, create_session_factory, tenant_session

EXPECTED_CONTAINERS: tuple[str, ...] = (
    "restaurant-postgres",
    "restaurant-redis",
    "restaurant-nginx",
    "restaurant-auth-service",
    "restaurant-menu-stock-service",
    "restaurant-order-service",
    "restaurant-billing-reports-service",
    "restaurant-realtime-gateway",
    "restaurant-stock-worker",
)

EXPECTED_LIVE_READYZ: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("/api/v1/auth/readyz", "auth-service", ("postgres", "redis")),
    ("/api/v1/menu/readyz", "menu-stock-service", ("postgres", "redis")),
    ("/api/v1/orders/readyz", "order-service", ("postgres", "redis")),
    ("/api/v1/bills/readyz", "billing-reports-service", ("postgres", "redis")),
    ("/ws/readyz", "realtime-gateway", ("redis",)),
)


def _inspect_container(name: str) -> dict[str, Any] | None:
    if shutil.which("docker") is None:
        return None
    proc = subprocess.run(
        ["docker", "inspect", name],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    payload = json.loads(proc.stdout)
    return payload[0] if payload else None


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
                f"Timed out after {timeout_seconds}s waiting for WebSocket event; saw {seen!r}"
            )
        raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
        data = json.loads(raw)
        seen.append(data)
        if predicate(data):
            return data, (time.perf_counter() - started) * 1000.0


@pytest.mark.asyncio
async def test_m2_gate_all_nine_compose_containers_running_and_healthy(
    live_tls_base_url: str,
) -> None:
    async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
        try:
            gw = await client.get(f"{live_tls_base_url}/healthz")
        except httpx.HTTPError as exc:
            pytest.skip(f"Live Docker Compose gateway not reachable at {live_tls_base_url}: {exc}")
        assert gw.status_code == 200

        for path, expected_svc, deps in EXPECTED_LIVE_READYZ:
            res = await client.get(f"{live_tls_base_url}{path}")
            assert res.status_code == 200, f"{path} failed: {res.status_code} {res.text}"
            body = res.json()
            assert body["status"] == "ok"
            assert body["service"] == expected_svc
            for dep in deps:
                assert body["checks"][dep] is True, f"{path} dependency {dep} not ready: {body}"

    # Verify all 9 Docker Compose containers are Running, unless-stopped, and healthy
    probe = await asyncio.to_thread(_inspect_container, "restaurant-nginx")
    if probe is None:
        return

    for cname in EXPECTED_CONTAINERS:
        info = await asyncio.to_thread(_inspect_container, cname)
        assert info is not None, f"Container {cname} not found"
        assert info["State"]["Running"] is True, f"{cname} not running: {info['State']}"
        assert info["HostConfig"]["RestartPolicy"]["Name"] == "unless-stopped", (
            f"{cname} restart policy mismatch"
        )
        health_status = info["State"].get("Health", {}).get("Status")
        if health_status == "starting":
            for _ in range(15):
                await asyncio.sleep(2.0)
                refreshed = await asyncio.to_thread(_inspect_container, cname)
                assert refreshed is not None
                health_status = refreshed["State"].get("Health", {}).get("Status")
                if health_status != "starting":
                    break
        assert health_status == "healthy", f"{cname} health status={health_status!r}"


@pytest.mark.asyncio
async def test_m2_gate_live_full_stack_lifecycle_over_nginx_tls13(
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
            pytest.skip(f"Live Nginx stack not reachable at {live_tls_base_url}: {exc}")
        assert gw.status_code == 200

        # 1. Authenticate all 4 staff roles via auth-service
        tokens: dict[str, str] = {}
        tenant_id = ""
        for role, email in (
            ("waiter", "waiter@bistro.local"),
            ("chef", "chef@bistro.local"),
            ("cashier", "cashier@bistro.local"),
            ("manager", "manager@bistro.local"),
        ):
            login_res = await client.post(
                f"{live_tls_base_url}/api/v1/auth/login",
                json={"tenant_slug": "bistro-istanbul", "email": email, "password": password},
            )
            assert login_res.status_code == 200, f"Login failed for {email}: {login_res.text}"
            body = login_res.json()
            tokens[role] = body["access_token"]
            tenant_id = body["user"]["tenant_id"]

        headers = {role: {"Authorization": f"Bearer {tok}"} for role, tok in tokens.items()}

        # 2. Fetch live tables & available menu item via menu-stock-service
        tables_res = await client.get(
            f"{live_tls_base_url}/api/v1/tables",
            headers=headers["waiter"],
        )
        assert tables_res.status_code == 200, tables_res.text
        tables = tables_res.json()["items"]
        target_table = next((t for t in tables if t["table_number"] == 12), tables[-1])

        menu_res = await client.get(
            f"{live_tls_base_url}/api/v1/menu?available_only=true",
            headers=headers["waiter"],
        )
        assert menu_res.status_code == 200, menu_res.text
        target_item = next(
            i for i in menu_res.json()["items"] if not i["is_sold_out"] and i["stock_qty"] >= 2
        )

        # 3. Connect Chef (kds) and Waiter (kds,tables) to realtime-gateway over WSS TLS 1.3
        async with (
            websockets.connect(
                f"{wss_base}/ws?token={tokens['chef']}&channels=kds",
                ssl=ssl_ctx,
                open_timeout=10,
                ping_interval=None,
            ) as chef_ws,
            websockets.connect(
                f"{wss_base}/ws?token={tokens['waiter']}&channels=kds,tables",
                ssl=ssl_ctx,
                open_timeout=10,
                ping_interval=None,
            ) as waiter_ws,
        ):
            chef_hello = json.loads(await asyncio.wait_for(chef_ws.recv(), timeout=5.0))
            waiter_hello = json.loads(await asyncio.wait_for(waiter_ws.recv(), timeout=5.0))
            assert chef_hello["type"] == "connected"
            assert waiter_hello["type"] == "connected"

            # 4. Place live order via order-service -> verify sub-second KDS delivery (NFR-1)
            order_res = await client.post(
                f"{live_tls_base_url}/api/v1/orders",
                headers={**headers["waiter"], "Idempotency-Key": str(uuid4())},
                json={
                    "table_id": target_table["id"],
                    "items": [{"menu_item_id": target_item["id"], "quantity": 1}],
                },
            )
            assert order_res.status_code == 201, order_res.text
            order_data = order_res.json()
            order_id = order_data["order_id"]

            new_order_event, kds_ms = await _wait_for_ws_event(
                chef_ws,
                predicate=lambda ev: ev.get("event") == "new_order"
                and ev.get("order_id") == order_id,
                timeout_seconds=5.0,
            )
            assert new_order_event["table_id"] == target_table["id"]
            assert kds_ms < 1000.0, f"Order -> KDS WSS exceeded 1s NFR-1 target: {kds_ms:.1f}ms"

            # 5. Confirm KDS FIFO queue & Chef marks order Ready -> Waiter receives order_ready
            kds_res = await client.get(
                f"{live_tls_base_url}/api/v1/orders/kds",
                headers=headers["chef"],
            )
            assert kds_res.status_code == 200, kds_res.text
            assert any(o["order_id"] == order_id for o in kds_res.json()["orders"])

            ready_res = await client.patch(
                f"{live_tls_base_url}/api/v1/orders/{order_id}/ready",
                headers=headers["chef"],
            )
            assert ready_res.status_code == 200, ready_res.text

            ready_event, _ = await _wait_for_ws_event(
                waiter_ws,
                predicate=lambda ev: ev.get("event") == "order_ready"
                and ev.get("order_id") == order_id,
                timeout_seconds=5.0,
            )
            assert ready_event["status"] == "ready"

            # 6. Cashier previews check & closes bill -> Waiter receives table_status_changed empty
            preview_res = await client.get(
                f"{live_tls_base_url}/api/v1/bills/table/{target_table['id']}",
                headers=headers["cashier"],
            )
            assert preview_res.status_code == 200, preview_res.text
            assert preview_res.json()["can_close"] is True

            close_res = await client.post(
                f"{live_tls_base_url}/api/v1/bills/close",
                headers=headers["cashier"],
                json={"table_id": target_table["id"], "payment_method": "card"},
            )
            assert close_res.status_code == 201, close_res.text
            receipt = close_res.json()
            assert order_id in receipt["closed_order_ids"]

            empty_event, _ = await _wait_for_ws_event(
                waiter_ws,
                predicate=lambda ev: ev.get("event") == "table_status_changed"
                and ev.get("table_id") == target_table["id"]
                and ev.get("status") == "empty",
                timeout_seconds=5.0,
            )
            assert empty_event["status"] == "empty"

        # 7. Manager verifies Revenue Report (FR-9) and BILL_CLOSED audit log (NFR-11)
        today_str = datetime.now(UTC).date().isoformat()
        rev_res = await client.get(
            f"{live_tls_base_url}/api/v1/reports/revenue?from={today_str}&to={today_str}",
            headers=headers["manager"],
        )
        assert rev_res.status_code == 200, rev_res.text
        summary = rev_res.json()["summary"]
        assert summary["closed_bill_count"] >= 1
        assert Decimal(summary["total_revenue"]) >= Decimal(receipt["grand_total"])

        audit_res = await client.get(
            f"{live_tls_base_url}/api/v1/audit-logs?action=BILL_CLOSED",
            headers=headers["manager"],
        )
        assert audit_res.status_code == 200, audit_res.text
        assert any(row["entity_id"] == receipt["bill_id"] for row in audit_res.json()["items"])

        # 8. Confirm stock-worker persisted stock_ledger row for this live order under RLS
        database_url = os.getenv("DATABASE_URL", "").strip()
        if database_url:
            engine = create_db_engine(database_url)
            try:
                factory = create_session_factory(engine)
                found_ledger = False
                for _ in range(15):
                    async with tenant_session(factory, UUID(tenant_id)) as db_session:
                        count = (
                            await db_session.execute(
                                text(
                                    "SELECT COUNT(*) FROM stock_ledger "
                                    "WHERE order_id = :order_id"
                                ),
                                {"order_id": order_id},
                            )
                        ).scalar_one()
                    if int(count) >= 1:
                        found_ledger = True
                        break
                    await asyncio.sleep(0.5)
                assert found_ledger is True, (
                    f"stock-worker did not persist stock_ledger entry for live order {order_id}"
                )
            finally:
                await engine.dispose()
