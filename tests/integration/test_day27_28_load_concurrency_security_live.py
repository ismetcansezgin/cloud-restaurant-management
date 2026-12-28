"""Day 27-28 live integration tests: 100-tenant load, concurrency torture, and security audit.

Covers `NFR-1` (p95 <= 1.0 s), `NFR-2` (100 concurrent tenants), `NFR-4` (Argon2id + RLS +
JWT tampering), and `NFR-8` (zero overselling & zero duplicate orders under parallel load).
"""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import os
import sys
from pathlib import Path
from uuid import uuid4

import asyncpg
import httpx
import pytest

from shared.config import BaseServiceSettings

ROOT_DIR = Path(__file__).resolve().parents[2]
BENCHMARK_SCRIPT = ROOT_DIR / "scripts" / "run_load_benchmark.py"
DEMO_PASSWORD = "DemoPass123!"


def _load_benchmark_module():
    spec = importlib.util.spec_from_file_location("run_load_benchmark", BENCHMARK_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _to_asyncpg_dsn(url: str) -> str:
    cleaned = url.strip()
    if cleaned.startswith("postgresql+asyncpg://"):
        return "postgresql://" + cleaned.removeprefix("postgresql+asyncpg://")
    return cleaned


async def _require_live_stack() -> tuple[str, str, str]:
    base_url = os.getenv("LIVE_TLS_BASE_URL", "https://localhost").rstrip("/")
    settings = BaseServiceSettings()
    admin_dsn = _to_asyncpg_dsn(os.getenv("DATABASE_ADMIN_URL") or settings.database_admin_url)
    app_dsn = _to_asyncpg_dsn(os.getenv("DATABASE_URL") or settings.database_url)

    try:
        conn = await asyncpg.connect(dsn=admin_dsn, timeout=5.0)
        await conn.close()
    except Exception as exc:
        pytest.skip(f"Live PostgreSQL not reachable: {exc}")

    try:
        async with httpx.AsyncClient(base_url=base_url, verify=False, timeout=10.0) as client:
            resp = await client.get("/api/v1/auth/readyz")
            if resp.status_code != 200:
                pytest.skip(f"Live TLS stack not ready: {resp.status_code}")
    except Exception as exc:
        pytest.skip(f"Live TLS stack not reachable at {base_url}: {exc}")

    return base_url, admin_dsn, app_dsn


async def _login(client: httpx.AsyncClient, tenant_slug: str, email: str, password: str) -> str:
    resp = await client.post(
        "/api/v1/auth/login",
        json={"tenant_slug": tenant_slug, "email": email, "password": password},
    )
    assert resp.status_code == 200, f"Login failed for {tenant_slug}/{email}: {resp.text}"
    return str(resp.json()["access_token"])


def _make_alg_none_jwt(payload: dict[str, object]) -> str:
    def _b64(obj: dict[str, object]) -> str:
        raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    return f"{_b64({'alg': 'none', 'typ': 'JWT'})}.{_b64(payload)}."


@pytest.mark.asyncio
async def test_day27_100_tenant_concurrent_load_and_kds_latency_live() -> None:
    base_url, admin_dsn, _ = await _require_live_stack()
    mod = _load_benchmark_module()

    report = await mod.run_100_tenant_benchmark(
        base_url=base_url,
        admin_dsn=admin_dsn,
        tenant_count=100,
        concurrency=25,
        max_p95_ms=1000.0,
        redis_url=os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0"),
    )
    summary_md = report.to_markdown()
    step_summary = os.getenv("GITHUB_STEP_SUMMARY")
    if step_summary:
        def _append_summary() -> None:
            with Path(step_summary).open("a", encoding="utf-8") as handle:
                handle.write("\n" + summary_md + "\n")

        await asyncio.to_thread(_append_summary)
    print("\n" + summary_md)
    assert report.passed is True, report.to_markdown()
    assert report.orders_delivered == 100
    assert report.error_count == 0
    assert report.latency is not None
    assert report.latency.p95_ms <= 1000.0


@pytest.mark.asyncio
async def test_day28_concurrency_torture_last_unit_stock_and_idempotency_storm_live() -> None:
    base_url, admin_dsn, _ = await _require_live_stack()
    table_number = 1800 + (uuid4().int % 900)
    suffix = uuid4().hex[:8]

    async with httpx.AsyncClient(
        base_url=base_url,
        verify=False,
        timeout=20.0,
        limits=httpx.Limits(max_connections=40),
    ) as client:
        mgr_tok = await _login(client, "bistro-istanbul", "manager@bistro.local", DEMO_PASSWORD)
        waiter_tok = await _login(client, "bistro-istanbul", "waiter@bistro.local", DEMO_PASSWORD)
        mgr_headers = {"Authorization": f"Bearer {mgr_tok}"}
        waiter_headers = {"Authorization": f"Bearer {waiter_tok}"}

        tbl = await client.post(
            "/api/v1/tables",
            headers=mgr_headers,
            json={
                "table_number": table_number,
                "name": f"Torture {table_number}",
                "capacity": 4,
            },
        )
        assert tbl.status_code == 201, tbl.text
        table_id = str(tbl.json()["id"])

        # 1. Last-1-unit stock race: 20 parallel orders -> exactly 1x 201, 19x 400 (NFR-8)
        item_resp = await client.post(
            "/api/v1/menu",
            headers=mgr_headers,
            json={
                "name": f"Last Unit Dish {suffix}",
                "category": "Mains",
                "description": "Day 28 concurrency test item",
                "price": "99.00",
                "stock_qty": 1,
                "is_available": True,
            },
        )
        assert item_resp.status_code == 201, item_resp.text
        item_id = str(item_resp.json()["id"])

        async def _submit_distinct_order() -> int:
            r = await client.post(
                "/api/v1/orders",
                headers={**waiter_headers, "Idempotency-Key": str(uuid4())},
                json={"table_id": table_id, "items": [{"menu_item_id": item_id, "quantity": 1}]},
            )
            return r.status_code

        race_statuses = await asyncio.gather(*(_submit_distinct_order() for _ in range(20)))
        assert race_statuses.count(201) == 1, f"Expected 1x 201, got {race_statuses}"
        assert race_statuses.count(400) == 19, f"Expected 19x 400, got {race_statuses}"

        conn = await asyncpg.connect(dsn=admin_dsn)
        try:
            rem_stock = int(
                await conn.fetchval(
                    "SELECT stock_qty FROM menu_items WHERE id = $1::uuid",
                    item_id,
                )
            )
            assert rem_stock == 0
        finally:
            await conn.close()

        # 2. Idempotency retry storm: 10 parallel retries with same UUID key -> 1 order (NFR-8)
        restock = await client.patch(
            f"/api/v1/menu/{item_id}/stock",
            headers=mgr_headers,
            json={"stock_qty": 10, "reason": "Day 28 idempotency storm"},
        )
        assert restock.status_code == 200, restock.text

        shared_key = str(uuid4())
        payload = {"table_id": table_id, "items": [{"menu_item_id": item_id, "quantity": 1}]}

        async def _submit_duplicate_order() -> tuple[int, str | None]:
            r = await client.post(
                "/api/v1/orders",
                headers={**waiter_headers, "Idempotency-Key": shared_key},
                json=payload,
            )
            oid = str(r.json()["order_id"]) if r.status_code in (200, 201) else None
            return r.status_code, oid

        storm_results = await asyncio.gather(*(_submit_duplicate_order() for _ in range(10)))
        statuses = [code for code, _ in storm_results]
        order_ids = {oid for _, oid in storm_results if oid is not None}
        assert all(code in (200, 201) for code in statuses), f"Unexpected statuses: {statuses}"
        assert len(order_ids) == 1, f"Expected 1 unique order_id, got {order_ids}"
        winner_order_id = next(iter(order_ids))

        conn = await asyncpg.connect(dsn=admin_dsn)
        try:
            order_count = int(
                await conn.fetchval(
                    "SELECT count(*) FROM orders WHERE id = $1::uuid",
                    winner_order_id,
                )
            )
            after_stock = int(
                await conn.fetchval(
                    "SELECT stock_qty FROM menu_items WHERE id = $1::uuid",
                    item_id,
                )
            )
            assert order_count == 1
            assert after_stock == 9, f"Expected stock decremented by 1 (9), got {after_stock}"
        finally:
            await conn.close()


@pytest.mark.asyncio
async def test_day28_security_audit_argon2id_jwt_tampering_and_rls_live() -> None:
    base_url, admin_dsn, app_dsn = await _require_live_stack()

    # 1. Argon2id hash audit across all active staff users (NFR-4)
    admin_conn = await asyncpg.connect(dsn=admin_dsn)
    try:
        hashes = await admin_conn.fetch(
            "SELECT email, password_hash FROM users WHERE is_active = true"
        )
        assert len(hashes) >= 8
        for row in hashes:
            assert str(row["password_hash"]).startswith("$argon2id$"), (
                f"User {row['email']} does not use Argon2id hash!"
            )
    finally:
        await admin_conn.close()

    # 2. PostgreSQL RLS audit: restaurant_app without app.tenant_id sees 0 rows (NFR-4)
    app_conn = await asyncpg.connect(dsn=app_dsn)
    try:
        for table in ("users", "orders", "bills", "audit_logs"):
            visible = int(await app_conn.fetchval(f'SELECT count(*) FROM "{table}"'))
            assert visible == 0, (
                f"RLS leak! Unscoped restaurant_app saw {visible} row(s) in {table}"
            )
    finally:
        await app_conn.close()

    # 3. JWT tampering, alg=none rejection, and cross-tenant isolation over TLS 1.3 (NFR-4/5)
    async with httpx.AsyncClient(base_url=base_url, verify=False, timeout=15.0) as client:
        bistro_mgr = await _login(client, "bistro-istanbul", "manager@bistro.local", DEMO_PASSWORD)
        aegean_mgr = await _login(client, "aegean-kitchen", "manager@aegean.local", DEMO_PASSWORD)

        parts = bistro_mgr.split(".")
        assert len(parts) == 3
        bad_sig = f"{parts[0]}.{parts[1]}.{'A' if parts[2][0] != 'A' else 'B'}{parts[2][1:]}"
        alg_none = _make_alg_none_jwt(
            {
                "sub": str(uuid4()),
                "tenant_id": str(uuid4()),
                "role": "manager",
                "type": "access",
                "jti": str(uuid4()),
                "iat": 1700000000,
                "exp": 1999999999,
            }
        )

        for forged in (bad_sig, alg_none):
            hdrs = {"Authorization": f"Bearer {forged}"}
            for path in ("/api/v1/auth/me", "/api/v1/orders/kds", "/api/v1/audit-logs"):
                res = await client.get(path, headers=hdrs)
                assert res.status_code == 401, f"Forged JWT accepted at {path}: {res.status_code}"

        bistro_tables = await client.get(
            "/api/v1/tables",
            headers={"Authorization": f"Bearer {bistro_mgr}"},
        )
        assert bistro_tables.status_code == 200
        bistro_table_id = str(bistro_tables.json()["items"][0]["id"])

        cross_preview = await client.get(
            f"/api/v1/bills/table/{bistro_table_id}",
            headers={"Authorization": f"Bearer {aegean_mgr}"},
        )
        assert cross_preview.status_code == 404, (
            f"Cross-tenant bill preview leak: {cross_preview.status_code}"
        )
