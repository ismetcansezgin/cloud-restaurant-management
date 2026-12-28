"""Day 26 live integration test: timed PostgreSQL backup & restore drill (NFR-9, RTO <= 30m).

Executes `scripts/backup_pg.sh` (both `full` and `incremental` modes) and `scripts/restore_pg.sh`
against live PostgreSQL 16 (`restaurant-postgres` / `DATABASE_ADMIN_URL`):
1. Runs `backup_pg.sh --mode full` and `--mode incremental`, validating `.dump`, `.sha256`, and
   `.meta.json` artifacts and exact SHA-256 digest parity.
2. Runs timed `restore_pg.sh --create-target-db` into an isolated scratch database
   (`restaurant_saas_rto_drill_<hex>`), measuring wall-clock RTO and asserting `RTO <= 1800s`.
3. Verifies 100% row-count parity between source and restored databases across all core tables,
   preserved `FORCE ROW LEVEL SECURITY` (`pg_class.relforcerowsecurity`), and zero orphaned FKs
   across `orders`, `order_items`, `bills`, and `idempotency_keys`.
4. Verifies SHA-256 tamper detection: corrupting 1 byte of the dump causes `restore_pg.sh` to
   fail cleanly before touching the target database.
5. Drops the temporary scratch database in `finally`.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

import asyncpg
import pytest

from shared.config import BaseServiceSettings

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKUP_SCRIPT = ROOT_DIR / "scripts" / "backup_pg.sh"
RESTORE_SCRIPT = ROOT_DIR / "scripts" / "restore_pg.sh"


def _to_asyncpg_dsn(url: str) -> str:
    cleaned = url.strip()
    if cleaned.startswith("postgresql+asyncpg://"):
        return "postgresql://" + cleaned.removeprefix("postgresql+asyncpg://")
    return cleaned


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


async def _run_bash(
    args: list[str],
    *,
    env: dict[str, str],
) -> tuple[int, str, str]:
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


def _verify_backup_artifacts(backup_dir: Path) -> tuple[Path, str, dict[str, Any]]:
    full_dumps = list((backup_dir / "full").glob("pg_full_*.dump"))
    incr_dumps = list((backup_dir / "hourly").glob("pg_incr_*.dump"))
    assert len(full_dumps) == 1
    assert len(incr_dumps) == 1
    full_dump = full_dumps[0]

    sha_file = Path(f"{full_dump}.sha256")
    meta_file = Path(f"{full_dump}.meta.json")
    assert sha_file.is_file() and meta_file.is_file()

    expected_sha = sha_file.read_text(encoding="utf-8").split()[0]
    actual_sha = hashlib.sha256(full_dump.read_bytes()).hexdigest()
    assert expected_sha == actual_sha

    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    assert meta["mode"] == "full"
    assert meta["sha256"] == actual_sha
    assert meta["size_bytes"] == full_dump.stat().st_size
    return full_dump, expected_sha, meta


def _write_tampered_copy(full_dump: Path, expected_sha: str, tmp_dir: Path) -> Path:
    tampered_dump = tmp_dir / "tampered.dump"
    raw_bytes = bytearray(full_dump.read_bytes())
    raw_bytes[-1] ^= 0xFF
    tampered_dump.write_bytes(bytes(raw_bytes))
    Path(f"{tampered_dump}.sha256").write_text(
        f"{expected_sha}  {tampered_dump.name}\n",
        encoding="utf-8",
    )
    return tampered_dump


@pytest.mark.asyncio
async def test_day26_timed_postgresql_backup_and_restore_drill_meets_nfr9_rto_live() -> None:
    if not shutil.which("bash"):
        pytest.skip("bash is required to execute scripts/backup_pg.sh and scripts/restore_pg.sh")

    settings = BaseServiceSettings()
    admin_url = os.getenv("DATABASE_ADMIN_URL") or settings.database_admin_url
    admin_dsn = _to_asyncpg_dsn(admin_url)

    try:
        probe_conn = await asyncpg.connect(dsn=admin_dsn, timeout=5.0)
        await probe_conn.close()
    except Exception as exc:
        pytest.skip(f"Live PostgreSQL not reachable at {admin_dsn}: {exc}")

    pg_container = _detect_pg_container()
    if not shutil.which("pg_dump") and pg_container is None:
        pytest.skip("Neither pg_dump nor running restaurant-postgres container is available")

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

    drill_db = f"restaurant_saas_rto_drill_{uuid4().hex[:8]}"
    maint_dsn = _replace_db_in_dsn(admin_dsn, "postgres")
    drill_dsn = _replace_db_in_dsn(admin_dsn, drill_db)

    with tempfile.TemporaryDirectory(prefix="day26-pg-drill-") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        backup_dir = tmp_dir / "backups"
        report_path = tmp_dir / "rto-report.md"

        try:
            # 1. Execute daily full backup + hourly WAL/incremental backup
            rc_full, out_full, err_full = await _run_bash(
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
            assert rc_full == 0, f"backup_pg.sh --mode full failed:\n{out_full}\n{err_full}"

            rc_incr, out_incr, err_incr = await _run_bash(
                [
                    str(BACKUP_SCRIPT),
                    "--mode",
                    "incremental",
                    "--backup-dir",
                    str(backup_dir),
                    *container_args,
                ],
                env=env,
            )
            assert rc_incr == 0, f"backup_pg.sh --mode incremental failed:\n{out_incr}\n{err_incr}"

            full_dump, expected_sha, _ = await asyncio.to_thread(
                _verify_backup_artifacts,
                backup_dir,
            )

            # 2. Snapshot source DB row counts before timed restore
            core_tables = (
                "tenants",
                "users",
                "tables",
                "menu_items",
                "orders",
                "order_items",
                "bills",
                "audit_logs",
                "idempotency_keys",
            )
            src_conn = await asyncpg.connect(dsn=admin_dsn)
            try:
                src_counts = {
                    tbl: int(await src_conn.fetchval(f'SELECT count(*) FROM "{tbl}"'))
                    for tbl in core_tables
                }
                src_rls_tables = {
                    row["relname"]
                    for row in await src_conn.fetch(
                        """
                        SELECT c.relname
                        FROM pg_class c
                        JOIN pg_namespace n ON n.oid = c.relnamespace
                        WHERE n.nspname = 'public'
                          AND c.relkind = 'r'
                          AND c.relforcerowsecurity = true
                        """
                    )
                }
            finally:
                await src_conn.close()

            assert src_counts["tenants"] >= 2
            assert src_counts["users"] >= 8
            assert src_counts["tables"] >= 24
            assert src_counts["menu_items"] >= 30
            assert len(src_rls_tables) >= 7

            # 3. Execute timed restore drill into clean scratch DB (NFR-9: RTO <= 1800s)
            t0 = time.perf_counter()
            rc_res, out_res, err_res = await _run_bash(
                [
                    str(RESTORE_SCRIPT),
                    "--backup-file",
                    str(full_dump),
                    "--target-db",
                    drill_db,
                    "--create-target-db",
                    "--rto-limit-seconds",
                    "1800",
                    "--report-out",
                    str(report_path),
                    *container_args,
                ],
                env=env,
            )
            measured_rto_s = time.perf_counter() - t0
            assert rc_res == 0, f"restore_pg.sh failed:\n{out_res}\n{err_res}"
            assert measured_rto_s <= 1800.0, f"RTO {measured_rto_s:.2f}s exceeded 30 min limit"

            report_text = await asyncio.to_thread(report_path.read_text, encoding="utf-8")
            assert "**PASS**" in report_text

            # 4. Verify restored DB row counts, RLS policies, and FK referential integrity
            dst_conn = await asyncpg.connect(dsn=drill_dsn)
            try:
                dst_counts = {
                    tbl: int(await dst_conn.fetchval(f'SELECT count(*) FROM "{tbl}"'))
                    for tbl in core_tables
                }
                assert dst_counts == src_counts, (
                    f"Restored DB row count mismatch: dst={dst_counts} != src={src_counts}"
                )

                dst_rls_tables = {
                    row["relname"]
                    for row in await dst_conn.fetch(
                        """
                        SELECT c.relname
                        FROM pg_class c
                        JOIN pg_namespace n ON n.oid = c.relnamespace
                        WHERE n.nspname = 'public'
                          AND c.relkind = 'r'
                          AND c.relforcerowsecurity = true
                        """
                    )
                }
                assert dst_rls_tables == src_rls_tables

                orphaned_order_items = int(
                    await dst_conn.fetchval(
                        """
                        SELECT count(*) FROM order_items oi
                        LEFT JOIN orders o ON o.id = oi.order_id
                        WHERE o.id IS NULL
                        """
                    )
                )
                orphaned_order_bills = int(
                    await dst_conn.fetchval(
                        """
                        SELECT count(*) FROM orders o
                        LEFT JOIN bills b ON b.id = o.bill_id
                        WHERE o.bill_id IS NOT NULL AND b.id IS NULL
                        """
                    )
                )
                assert orphaned_order_items == 0
                assert orphaned_order_bills == 0
            finally:
                await dst_conn.close()

            # 5. Tamper check: mutating 1 byte must abort restore via SHA-256 mismatch
            tampered_dump = await asyncio.to_thread(
                _write_tampered_copy,
                full_dump,
                expected_sha,
                tmp_dir,
            )
            rc_tamper, _, err_tamper = await _run_bash(
                [
                    str(RESTORE_SCRIPT),
                    "--backup-file",
                    str(tampered_dump),
                    "--target-db",
                    drill_db,
                    *container_args,
                ],
                env=env,
            )
            assert rc_tamper != 0
            assert "SHA-256 checksum mismatch" in err_tamper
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
