"""Verify restored PostgreSQL referential integrity across core SaaS tables (Day 26 — NFR-9).

Validates row-count parity (when ``--source-dsn`` is supplied), ``FORCE ROW LEVEL SECURITY``
preservation, and zero orphaned foreign keys across ``orders``, ``order_items``, ``bills``,
``stock_ledger``, ``audit_logs``, and ``idempotency_keys``.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

CORE_TABLES: tuple[str, ...] = (
    "tenants",
    "users",
    "tables",
    "menu_items",
    "orders",
    "order_items",
    "bills",
    "stock_ledger",
    "audit_logs",
    "idempotency_keys",
)

TRANSACTIONAL_TABLES: tuple[str, ...] = (
    "orders",
    "order_items",
    "bills",
    "idempotency_keys",
)

INTEGRITY_QUERIES: dict[str, str] = {
    "orphaned_order_items_order": """
        SELECT count(*)
        FROM order_items oi
        LEFT JOIN orders o ON o.id = oi.order_id AND o.tenant_id = oi.tenant_id
        WHERE o.id IS NULL
    """,
    "orphaned_order_items_menu": """
        SELECT count(*)
        FROM order_items oi
        LEFT JOIN menu_items m ON m.id = oi.menu_item_id AND m.tenant_id = oi.tenant_id
        WHERE m.id IS NULL
    """,
    "orphaned_orders_table": """
        SELECT count(*)
        FROM orders o
        LEFT JOIN tables t ON t.id = o.table_id AND t.tenant_id = o.tenant_id
        WHERE t.id IS NULL
    """,
    "orphaned_orders_bill": """
        SELECT count(*)
        FROM orders o
        LEFT JOIN bills b ON b.id = o.bill_id AND b.tenant_id = o.tenant_id
        WHERE o.bill_id IS NOT NULL AND b.id IS NULL
    """,
    "paid_orders_missing_bill": """
        SELECT count(*)
        FROM orders o
        WHERE o.status = 'paid' AND o.bill_id IS NULL
    """,
    "orphaned_bills_table": """
        SELECT count(*)
        FROM bills b
        LEFT JOIN tables t ON t.id = b.table_id AND t.tenant_id = b.tenant_id
        WHERE t.id IS NULL
    """,
    "orphaned_bills_cashier": """
        SELECT count(*)
        FROM bills b
        LEFT JOIN users u ON u.id = b.cashier_user_id AND u.tenant_id = b.tenant_id
        WHERE b.cashier_user_id IS NOT NULL AND u.id IS NULL
    """,
    "orphaned_idempotency_tenant": """
        SELECT count(*)
        FROM idempotency_keys ik
        LEFT JOIN tenants t ON t.id = ik.tenant_id
        WHERE t.id IS NULL
    """,
    "orphaned_idempotency_order": """
        SELECT count(*)
        FROM idempotency_keys ik
        LEFT JOIN orders o
          ON o.id::text = (ik.response_body->>'order_id')
         AND o.tenant_id = ik.tenant_id
        WHERE ik.response_status = 201
          AND (ik.response_body ? 'order_id')
          AND o.id IS NULL
    """,
    "orphaned_stock_ledger": """
        SELECT count(*)
        FROM stock_ledger sl
        LEFT JOIN menu_items m ON m.id = sl.menu_item_id AND m.tenant_id = sl.tenant_id
        LEFT JOIN orders o ON o.id = sl.order_id AND o.tenant_id = sl.tenant_id
        WHERE m.id IS NULL OR (sl.order_id IS NOT NULL AND o.id IS NULL)
    """,
}

_RLS_TABLES_SQL = """
    SELECT c.relname
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'public'
      AND c.relkind = 'r'
      AND c.relforcerowsecurity = true
    ORDER BY c.relname ASC
"""


@dataclass(frozen=True, slots=True)
class IntegrityCheckResult:
    """Result of a single referential-integrity SQL check."""

    name: str
    violation_count: int

    @property
    def passed(self) -> bool:
        return self.violation_count == 0


@dataclass(frozen=True, slots=True)
class RestoredDbIntegrityReport:
    """Structured report produced by restored-database integrity verification."""

    passed: bool
    target_counts: dict[str, int]
    source_counts: dict[str, int] | None
    rls_forced_tables: tuple[str, ...]
    checks: tuple[IntegrityCheckResult, ...]
    violations: tuple[str, ...]

    def to_markdown(self) -> str:
        """Render the verification report as clean Markdown."""
        timestamp = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        verdict = "PASS" if self.passed else "FAIL"
        lines = [
            "# Restored PostgreSQL Referential Integrity Report (NFR-9)",
            "",
            f"- **Timestamp (UTC):** {timestamp}",
            f"- **Verdict:** **{verdict}**",
            f"- **FORCE RLS Tables ({len(self.rls_forced_tables)}):** "
            f"`{', '.join(self.rls_forced_tables) or 'none'}`",
            "",
            "## Core Table Row Counts",
            "",
            "| Table | Restored Count | Source Count | Parity |",
            "| :--- | ---: | ---: | :--- |",
        ]
        for table in CORE_TABLES:
            dst = self.target_counts.get(table, 0)
            if self.source_counts is None:
                lines.append(f"| `{table}` | {dst} | n/a | n/a |")
            else:
                src = self.source_counts.get(table, 0)
                parity = "OK" if dst == src else "MISMATCH"
                lines.append(f"| `{table}` | {dst} | {src} | {parity} |")

        lines.extend(
            [
                "",
                "## Referential Integrity Checks",
                "",
                "| Check | Violations | Status |",
                "| :--- | ---: | :--- |",
            ]
        )
        for check in self.checks:
            status = "PASS" if check.passed else "FAIL"
            lines.append(f"| `{check.name}` | {check.violation_count} | {status} |")

        if self.violations:
            lines.extend(["", "## Violations", ""])
            for violation in self.violations:
                lines.append(f"- {violation}")

        return "\n".join(lines) + "\n"


def to_asyncpg_dsn(url: str) -> str:
    """Normalize SQLAlchemy ``postgresql+asyncpg://`` URLs to plain ``postgresql://`` DSNs."""
    cleaned = url.strip()
    if cleaned.startswith("postgresql+asyncpg://"):
        return "postgresql://" + cleaned.removeprefix("postgresql+asyncpg://")
    return cleaned


def evaluate_integrity_snapshot(
    *,
    target_counts: Mapping[str, int],
    orphan_counts: Mapping[str, int],
    rls_forced_tables: Sequence[str],
    source_counts: Mapping[str, int] | None = None,
    source_rls_forced_tables: Sequence[str] | None = None,
    min_rls_tables: int = 7,
    require_transactional_rows: bool = False,
) -> RestoredDbIntegrityReport:
    """Evaluate collected counts and checks into a structured integrity report."""
    normalized_target = {tbl: int(target_counts.get(tbl, 0)) for tbl in CORE_TABLES}
    normalized_source = (
        {tbl: int(source_counts.get(tbl, 0)) for tbl in CORE_TABLES}
        if source_counts is not None
        else None
    )
    normalized_rls = tuple(sorted(set(rls_forced_tables)))

    checks: list[IntegrityCheckResult] = []
    violations: list[str] = []

    for name in INTEGRITY_QUERIES:
        count = int(orphan_counts.get(name, 0))
        checks.append(IntegrityCheckResult(name=name, violation_count=count))
        if count != 0:
            violations.append(f"{name}: {count} violation(s)")

    if normalized_source is not None:
        for table in CORE_TABLES:
            if normalized_target[table] != normalized_source[table]:
                violations.append(
                    f"row_count_mismatch:{table}: "
                    f"restored={normalized_target[table]} != source={normalized_source[table]}"
                )

    if len(normalized_rls) < min_rls_tables:
        violations.append(
            f"rls_forced_table_count_below_minimum: "
            f"found={len(normalized_rls)} < min={min_rls_tables}"
        )

    if source_rls_forced_tables is not None:
        normalized_src_rls = tuple(sorted(set(source_rls_forced_tables)))
        if normalized_rls != normalized_src_rls:
            violations.append(
                f"rls_forced_tables_mismatch: "
                f"restored={list(normalized_rls)} != source={list(normalized_src_rls)}"
            )

    if require_transactional_rows:
        for table in TRANSACTIONAL_TABLES:
            if normalized_target[table] <= 0:
                violations.append(
                    f"missing_transactional_rows:{table}: expected > 0, got 0"
                )

    return RestoredDbIntegrityReport(
        passed=len(violations) == 0,
        target_counts=normalized_target,
        source_counts=normalized_source,
        rls_forced_tables=normalized_rls,
        checks=tuple(checks),
        violations=tuple(violations),
    )


async def _fetch_table_counts(conn: Any) -> dict[str, int]:
    return {
        table: int(await conn.fetchval(f'SELECT count(*) FROM "{table}"'))
        for table in CORE_TABLES
    }


async def _fetch_rls_forced_tables(conn: Any) -> tuple[str, ...]:
    rows = await conn.fetch(_RLS_TABLES_SQL)
    return tuple(str(row["relname"]) for row in rows)


async def verify_database_integrity(
    target_dsn: str,
    *,
    source_dsn: str | None = None,
    min_rls_tables: int = 7,
    require_transactional_rows: bool = False,
    connect_timeout: float = 10.0,
) -> RestoredDbIntegrityReport:
    """Connect to PostgreSQL and verify referential integrity, row parity, and RLS."""
    import asyncpg

    dst_conn = await asyncpg.connect(dsn=to_asyncpg_dsn(target_dsn), timeout=connect_timeout)
    try:
        target_counts = await _fetch_table_counts(dst_conn)
        target_rls = await _fetch_rls_forced_tables(dst_conn)
        orphan_counts = {
            name: int(await dst_conn.fetchval(query))
            for name, query in INTEGRITY_QUERIES.items()
        }
    finally:
        await dst_conn.close()

    source_counts: dict[str, int] | None = None
    source_rls: tuple[str, ...] | None = None
    if source_dsn:
        src_conn = await asyncpg.connect(dsn=to_asyncpg_dsn(source_dsn), timeout=connect_timeout)
        try:
            source_counts = await _fetch_table_counts(src_conn)
            source_rls = await _fetch_rls_forced_tables(src_conn)
        finally:
            await src_conn.close()

    return evaluate_integrity_snapshot(
        target_counts=target_counts,
        orphan_counts=orphan_counts,
        rls_forced_tables=target_rls,
        source_counts=source_counts,
        source_rls_forced_tables=source_rls,
        min_rls_tables=min_rls_tables,
        require_transactional_rows=require_transactional_rows,
    )


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Verify restored PostgreSQL referential integrity (Day 26 — NFR-9)."
    )
    parser.add_argument("--target-dsn", required=True, help="Restored PostgreSQL DSN.")
    parser.add_argument("--source-dsn", default=None, help="Optional source PostgreSQL DSN.")
    parser.add_argument(
        "--min-rls-tables",
        type=int,
        default=7,
        help="Minimum number of public tables with FORCE ROW LEVEL SECURITY.",
    )
    parser.add_argument(
        "--require-transactional-rows",
        action="store_true",
        help="Require non-zero rows in orders, order_items, bills, and idempotency_keys.",
    )
    parser.add_argument(
        "--report-out",
        type=Path,
        default=None,
        help="Optional Markdown report output path.",
    )
    return parser.parse_args(argv)


async def _async_main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    report = await verify_database_integrity(
        args.target_dsn,
        source_dsn=args.source_dsn,
        min_rls_tables=args.min_rls_tables,
        require_transactional_rows=args.require_transactional_rows,
    )
    markdown = report.to_markdown()
    if args.report_out is not None:
        args.report_out.parent.mkdir(parents=True, exist_ok=True)
        args.report_out.write_text(markdown, encoding="utf-8")
    print(markdown, end="")
    return 0 if report.passed else 1


def main(argv: Sequence[str] | None = None) -> int:
    return asyncio.run(_async_main(argv))


if __name__ == "__main__":
    sys.exit(main())
