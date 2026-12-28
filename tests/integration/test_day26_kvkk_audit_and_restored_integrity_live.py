"""Day 26 live integration test: KVKK anonymization, 12-month audit export, and DB integrity.

Exercises the live TLS Docker Compose stack (`LIVE_TLS_BASE_URL` + `DATABASE_ADMIN_URL`):
1. Logs in as Bistro manager, waiter, chef, cashier, and Aegean manager.
2. Creates a dedicated Bistro table, submits an order with `Idempotency-Key`, replays the key
   (verifying identical `order_id`), advances the order to `delivered`, and closes the bill.
3. Creates a temporary Bistro staff user, logs in as that user, anonymizes them via
   `DELETE /api/v1/auth/users/{user_id}` (`NFR-10`), verifies login returns `401`, and verifies
   redacted columns in PostgreSQL.
4. Queries `GET /api/v1/audit-logs` over a 365-day window (`format=json` and `format=csv`,
   `NFR-11`), verifies `USER_ANONYMIZED` and `BILL_CLOSED` rows, and confirms Aegean cannot see
   Bistro's audit events.
5. Takes a live PostgreSQL backup and restores into a scratch DB, then runs
   `scripts/verify_restored_db_integrity.py` with `require_transactional_rows=True` verifying
   row-count parity, `FORCE ROW LEVEL SECURITY`, and zero orphaned foreign keys across `orders`,
   `order_items`, `bills`, `stock_ledger`, `audit_logs`, and `idempotency_keys`.
"""

from __future__ import annotations

import asyncio
import csv
import importlib.util
import io
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

import asyncpg
import httpx
import pytest

from shared.config import BaseServiceSettings

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKUP_SCRIPT = ROOT_DIR / "scripts" / "backup_pg.sh"
RESTORE_SCRIPT = ROOT_DIR / "scripts" / "restore_pg.sh"
VERIFIER_PATH = ROOT_DIR / "scripts" / "verify_restored_db_integrity.py"

DEMO_PASSWORD = "DemoPass123!"


def _load_verifier():
    spec = importlib.util.spec_from_file_location("verify_restored_db_integrity", VERIFIER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _replace_db_in_dsn(dsn: str, new_db: str) -> str:
    parsed = urlparse(dsn)
    return parsed._replace(path=f"/{new_db}").geturl()


def _detect_pg_container() -> str | None:
    if not shutil.which("docker"):
        return None
    res = subprocess.run(
        ["docker", "inspect", "-f", "{{.State.Running}}", "restaurant-postgres"],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode == 0 and res.stdout.strip() == "true":
        return "restaurant-postgres"
    return None


async def _run_bash(args: list[str], *, env: dict[str, str]) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        "bash",
        *args,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out_bytes, err_bytes = await proc.communicate()
    return (
        int(proc.returncode or 0),
        out_bytes.decode("utf-8", errors="replace"),
        err_bytes.decode("utf-8", errors="replace"),
    )


async def _login(client: httpx.AsyncClient, tenant_slug: str, email: str, password: str) -> str:
    resp = await client.post(
        "/api/v1/auth/login",
        json={"tenant_slug": tenant_slug, "email": email, "password": password},
    )
    assert resp.status_code == 200, f"Login failed for {tenant_slug}/{email}: {resp.text}"
    return str(resp.json()["access_token"])


@pytest.mark.asyncio
async def test_day26_kvkk_anonymization_audit_export_and_restored_integrity_live() -> None:
    if not shutil.which("bash"):
        pytest.skip("bash is required for live backup/restore integrity check")

    base_url = os.getenv("LIVE_TLS_BASE_URL", "https://localhost").rstrip("/")
    settings = BaseServiceSettings()
    verifier = _load_verifier()
    admin_url = os.getenv("DATABASE_ADMIN_URL") or settings.database_admin_url
    admin_dsn = verifier.to_asyncpg_dsn(admin_url)

    try:
        probe_conn = await asyncpg.connect(dsn=admin_dsn, timeout=5.0)
        await probe_conn.close()
    except Exception as exc:
        pytest.skip(f"Live PostgreSQL not reachable at {admin_dsn}: {exc}")

    try:
        async with httpx.AsyncClient(base_url=base_url, verify=False, timeout=15.0) as client:
            health = await client.get("/api/v1/auth/readyz")
            if health.status_code != 200:
                pytest.skip(f"Live TLS stack not ready: {health.status_code}")
    except Exception as exc:
        pytest.skip(f"Live TLS stack not reachable at {base_url}: {exc}")

    pg_container = _detect_pg_container()
    if not shutil.which("pg_dump") and pg_container is None:
        pytest.skip("Neither pg_dump nor running restaurant-postgres container is available")

    suffix = uuid4().hex[:8]
    temp_email = f"kvkk-temp-{suffix}@bistro.local"
    temp_password = f"KvkkTest!{suffix}"
    table_number = 900 + (uuid4().int % 900)

    async with httpx.AsyncClient(base_url=base_url, verify=False, timeout=15.0) as client:
        bistro_mgr_token = await _login(
            client, "bistro-istanbul", "manager@bistro.local", DEMO_PASSWORD
        )
        bistro_waiter_token = await _login(
            client, "bistro-istanbul", "waiter@bistro.local", DEMO_PASSWORD
        )
        bistro_chef_token = await _login(
            client, "bistro-istanbul", "chef@bistro.local", DEMO_PASSWORD
        )
        bistro_cashier_token = await _login(
            client, "bistro-istanbul", "cashier@bistro.local", DEMO_PASSWORD
        )
        aegean_mgr_token = await _login(
            client, "aegean-kitchen", "manager@aegean.local", DEMO_PASSWORD
        )

        mgr_headers = {"Authorization": f"Bearer {bistro_mgr_token}"}
        waiter_headers = {"Authorization": f"Bearer {bistro_waiter_token}"}
        chef_headers = {"Authorization": f"Bearer {bistro_chef_token}"}
        cashier_headers = {"Authorization": f"Bearer {bistro_cashier_token}"}
        aegean_headers = {"Authorization": f"Bearer {aegean_mgr_token}"}

        # 1. Create an isolated table and pick an in-stock Bistro menu item
        tbl_resp = await client.post(
            "/api/v1/tables",
            headers=mgr_headers,
            json={
                "table_number": table_number,
                "name": f"KVKK Drill {table_number}",
                "capacity": 4,
            },
        )
        assert tbl_resp.status_code == 201, tbl_resp.text
        table_id = str(tbl_resp.json()["id"])

        menu_resp = await client.get("/api/v1/menu", headers=waiter_headers)
        assert menu_resp.status_code == 200, menu_resp.text
        in_stock = next(
            item
            for item in menu_resp.json()["items"]
            if item["is_available"] and item["stock_qty"] >= 2
        )
        menu_item_id = str(in_stock["id"])

        # 2. Submit order with Idempotency-Key, replay key, advance to delivered, close bill
        idem_key = str(uuid4())
        order_payload = {
            "table_id": table_id,
            "items": [{"menu_item_id": menu_item_id, "quantity": 1}],
        }
        ord_1 = await client.post(
            "/api/v1/orders",
            headers={**waiter_headers, "Idempotency-Key": idem_key},
            json=order_payload,
        )
        assert ord_1.status_code == 201, ord_1.text
        order_id = str(ord_1.json()["order_id"])

        ord_2 = await client.post(
            "/api/v1/orders",
            headers={**waiter_headers, "Idempotency-Key": idem_key},
            json=order_payload,
        )
        assert ord_2.status_code in (200, 201), ord_2.text
        assert str(ord_2.json()["order_id"]) == order_id

        for step, hdrs in (
            ("preparing", chef_headers),
            ("ready", chef_headers),
            ("delivered", waiter_headers),
        ):
            tr = await client.patch(f"/api/v1/orders/{order_id}/{step}", headers=hdrs)
            assert tr.status_code == 200, f"Transition {step} failed: {tr.text}"

        bill_resp = await client.post(
            "/api/v1/bills/close",
            headers=cashier_headers,
            json={"table_id": table_id, "payment_method": "card"},
        )
        assert bill_resp.status_code == 201, bill_resp.text
        bill_id = str(bill_resp.json()["bill_id"])

        # 3. Create temp staff user, verify login, KVKK-anonymize, verify login rejected (NFR-10)
        usr_resp = await client.post(
            "/api/v1/auth/users",
            headers=mgr_headers,
            json={
                "full_name": "Temporary KVKK Staff",
                "email": temp_email,
                "password": temp_password,
                "role": "waiter",
            },
        )
        assert usr_resp.status_code == 201, usr_resp.text
        temp_user_id = str(usr_resp.json()["id"])

        await _login(client, "bistro-istanbul", temp_email, temp_password)

        anon_resp = await client.delete(f"/api/v1/auth/users/{temp_user_id}", headers=mgr_headers)
        assert anon_resp.status_code == 200, anon_resp.text
        assert anon_resp.json()["is_active"] is False

        denied = await client.post(
            "/api/v1/auth/login",
            json={"tenant_slug": "bistro-istanbul", "email": temp_email, "password": temp_password},
        )
        assert denied.status_code == 401

        conn = await asyncpg.connect(dsn=admin_dsn)
        try:
            row = await conn.fetchrow(
                "SELECT full_name, email, password_hash, is_active FROM users WHERE id = $1::uuid",
                temp_user_id,
            )
            assert row is not None
            assert row["full_name"] == "Deleted User"
            assert row["email"] == f"anonymized-{temp_user_id}@redacted.local"
            assert row["password_hash"] == "!ANONYMIZED"
            assert row["is_active"] is False
        finally:
            await conn.close()

        # 4. Query 12-month audit logs in JSON & CSV and verify cross-tenant isolation (NFR-11)
        today = datetime.now(UTC).date()
        year_ago = today - timedelta(days=365)

        anon_audit = await client.get(
            "/api/v1/audit-logs",
            headers=mgr_headers,
            params={
                "action": "USER_ANONYMIZED",
                "from": year_ago.isoformat(),
                "to": today.isoformat(),
                "format": "json",
            },
        )
        assert anon_audit.status_code == 200, anon_audit.text
        assert anon_audit.headers.get("cache-control") == "no-store"
        assert any(item["entity_id"] == temp_user_id for item in anon_audit.json()["items"])

        bill_csv = await client.get(
            "/api/v1/audit-logs",
            headers=mgr_headers,
            params={
                "action": "BILL_CLOSED",
                "from": year_ago.isoformat(),
                "to": today.isoformat(),
                "format": "csv",
            },
        )
        assert bill_csv.status_code == 200, bill_csv.text
        assert "text/csv" in bill_csv.headers.get("content-type", "")
        csv_rows = list(csv.reader(io.StringIO(bill_csv.text)))
        assert csv_rows[0] == [
            "id",
            "tenant_id",
            "user_id",
            "action",
            "entity_type",
            "entity_id",
            "metadata",
            "created_at",
        ]
        assert any(row[5] == bill_id for row in csv_rows[1:])

        aegean_audit = await client.get(
            "/api/v1/audit-logs",
            headers=aegean_headers,
            params={
                "action": "USER_ANONYMIZED",
                "from": year_ago.isoformat(),
                "to": today.isoformat(),
            },
        )
        assert aegean_audit.status_code == 200
        assert not any(item["entity_id"] == temp_user_id for item in aegean_audit.json()["items"])

    # Wait for async stock-worker to persist the stock_ledger row before snapshotting backup
    conn = await asyncpg.connect(dsn=admin_dsn)
    try:
        for _ in range(50):
            has_ledger = await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM stock_ledger WHERE order_id = $1::uuid)",
                order_id,
            )
            if has_ledger:
                break
            await asyncio.sleep(0.1)
    finally:
        await conn.close()

    # 5. Live backup + restore + full referential integrity check across populated tables
    parsed = urlparse(admin_dsn)
    env = os.environ.copy()
    env.update(
        {
            "PGHOST": parsed.hostname or "127.0.0.1",
            "PGPORT": str(parsed.port or 5432),
            "PGUSER": parsed.username or "postgres",
            "PGPASSWORD": parsed.password or "",
            "PGDATABASE": parsed.path.lstrip("/") or "restaurant_saas",
        }
    )
    container_args = ["--container", pg_container] if pg_container else []
    drill_db = f"restaurant_saas_integrity_{suffix}"
    maint_dsn = _replace_db_in_dsn(admin_dsn, "postgres")
    drill_dsn = _replace_db_in_dsn(admin_dsn, drill_db)

    with tempfile.TemporaryDirectory(prefix="day26-integrity-") as tmp_dir_str:
        backup_dir = Path(tmp_dir_str) / "backups"
        try:
            rc_b, out_b, err_b = await _run_bash(
                [
                    str(BACKUP_SCRIPT),
                    "--mode",
                    "full",
                    "--backup-dir",
                    str(backup_dir),
                    *container_args,
                ],
                env=env,
            )
            assert rc_b == 0, f"backup_pg.sh failed:\n{out_b}\n{err_b}"

            full_dump = next((backup_dir / "full").glob("pg_full_*.dump"))
            rc_r, out_r, err_r = await _run_bash(
                [
                    str(RESTORE_SCRIPT),
                    "--backup-file",
                    str(full_dump),
                    "--target-db",
                    drill_db,
                    "--create-target-db",
                    "--rto-limit-seconds",
                    "1800",
                    *container_args,
                ],
                env=env,
            )
            assert rc_r == 0, f"restore_pg.sh failed:\n{out_r}\n{err_r}"

            report = await verifier.verify_database_integrity(
                drill_dsn,
                source_dsn=admin_dsn,
                require_transactional_rows=True,
            )
            assert report.passed is True, report.to_markdown()
            assert report.target_counts["orders"] >= 1
            assert report.target_counts["order_items"] >= 1
            assert report.target_counts["bills"] >= 1
            assert report.target_counts["idempotency_keys"] >= 1
            assert report.target_counts["audit_logs"] >= 1
        finally:
            maint_conn = await asyncpg.connect(dsn=maint_dsn)
            try:
                await maint_conn.execute(
                    """
                    SELECT pg_terminate_backend(pid)
                    FROM pg_stat_activity
                    WHERE datname = $1 AND pid <> pg_backend_pid()
                    """,
                    drill_db,
                )
                await maint_conn.execute(f'DROP DATABASE IF EXISTS "{drill_db}"')
            finally:
                await maint_conn.close()
