"""Unit tests for Day 26 KVKK compliance docs, 12-month audit export, and DB integrity verifier."""

from __future__ import annotations

import csv
import importlib
import importlib.util
import io
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from shared.models import AuditLog

ROOT_DIR = Path(__file__).resolve().parents[2]
VERIFIER_PATH = ROOT_DIR / "scripts" / "verify_restored_db_integrity.py"
KVKK_DOC_PATH = ROOT_DIR / "docs" / "kvkk-compliance.md"
MANAGER_DASHBOARD_TS_PATH = ROOT_DIR / "frontend" / "src" / "lib" / "managerDashboard.ts"
MENU_SERVICE_DIR = ROOT_DIR / "services" / "menu-stock-service"


def _load_verifier():
    spec = importlib.util.spec_from_file_location("verify_restored_db_integrity", VERIFIER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _load_audit_router():
    for name in [k for k in sys.modules if k == "app" or k.startswith("app.")]:
        sys.modules.pop(name, None)
    sys.path.insert(0, str(MENU_SERVICE_DIR))
    try:
        return importlib.import_module("app.audit_router")
    finally:
        if sys.path and sys.path[0] == str(MENU_SERVICE_DIR):
            sys.path.pop(0)


def _base_counts(**overrides: int) -> dict[str, int]:
    counts = {
        "tenants": 2,
        "users": 8,
        "tables": 24,
        "menu_items": 30,
        "orders": 4,
        "order_items": 7,
        "bills": 2,
        "stock_ledger": 7,
        "audit_logs": 20,
        "idempotency_keys": 4,
    }
    counts.update(overrides)
    return counts


def _zero_orphans(verifier, **overrides: int) -> dict[str, int]:
    orphans = {name: 0 for name in verifier.INTEGRITY_QUERIES}
    orphans.update(overrides)
    return orphans


def test_evaluate_integrity_snapshot_passes_when_clean_with_parity() -> None:
    verifier = _load_verifier()
    rls_tables = [
        "audit_logs",
        "bills",
        "idempotency_keys",
        "menu_items",
        "order_items",
        "orders",
        "stock_ledger",
        "tables",
        "users",
    ]
    report = verifier.evaluate_integrity_snapshot(
        target_counts=_base_counts(),
        source_counts=_base_counts(),
        orphan_counts=_zero_orphans(verifier),
        rls_forced_tables=rls_tables,
        source_rls_forced_tables=rls_tables,
        require_transactional_rows=True,
    )
    assert report.passed is True
    assert report.violations == ()
    md = report.to_markdown()
    assert "**PASS**" in md
    assert "idempotency_keys" in md
    assert "order_items" in md


@pytest.mark.parametrize(
    "check_name",
    [
        "orphaned_order_items_order",
        "orphaned_order_items_menu",
        "orphaned_orders_table",
        "orphaned_orders_bill",
        "paid_orders_missing_bill",
        "orphaned_bills_table",
        "orphaned_bills_cashier",
        "orphaned_idempotency_tenant",
        "orphaned_idempotency_order",
        "orphaned_stock_ledger",
    ],
)
def test_evaluate_integrity_snapshot_flags_each_orphan_check(check_name: str) -> None:
    verifier = _load_verifier()
    report = verifier.evaluate_integrity_snapshot(
        target_counts=_base_counts(),
        orphan_counts=_zero_orphans(verifier, **{check_name: 2}),
        rls_forced_tables=["t1", "t2", "t3", "t4", "t5", "t6", "t7"],
    )
    assert report.passed is False
    assert any(check_name in v for v in report.violations)
    assert "**FAIL**" in report.to_markdown()


def test_evaluate_integrity_snapshot_flags_parity_rls_and_missing_transactional_rows() -> None:
    verifier = _load_verifier()
    report = verifier.evaluate_integrity_snapshot(
        target_counts=_base_counts(orders=0, bills=1),
        source_counts=_base_counts(orders=4, bills=2),
        orphan_counts=_zero_orphans(verifier),
        rls_forced_tables=["orders", "bills"],
        source_rls_forced_tables=[
            "orders",
            "bills",
            "users",
            "tables",
            "menu_items",
            "order_items",
            "audit_logs",
        ],
        require_transactional_rows=True,
    )
    assert report.passed is False
    joined = "\n".join(report.violations)
    assert "row_count_mismatch:orders" in joined
    assert "row_count_mismatch:bills" in joined
    assert "rls_forced_table_count_below_minimum" in joined
    assert "rls_forced_tables_mismatch" in joined
    assert "missing_transactional_rows:orders" in joined


def test_integrity_sql_uses_response_status_column_for_idempotency_keys() -> None:
    verifier = _load_verifier()
    sql = verifier.INTEGRITY_QUERIES["orphaned_idempotency_order"]
    assert "response_status = 201" in sql
    assert "response_body->>'order_id'" in sql


def test_kvkk_compliance_doc_documents_required_nfr10_and_nfr11_controls() -> None:
    assert KVKK_DOC_PATH.is_file()
    text = KVKK_DOC_PATH.read_text(encoding="utf-8")
    for required in (
        "NFR-10",
        "NFR-11",
        "DELETE /api/v1/auth/users/{user_id}",
        "USER_ANONYMIZED",
        "Deleted User",
        "!ANONYMIZED",
        "GET /api/v1/audit-logs",
        "format=json|csv",
        "12 months (365 days)",
        "FORCE ROW LEVEL SECURITY",
        "Argon2id",
        "TLS 1.3",
        "72 hours",
        "30 days",
    ):
        assert required in text, f"Missing required KVKK doc reference: {required}"


def test_audit_router_12_month_bounds_and_frontend_csv_header_parity() -> None:
    audit_router = _load_audit_router()
    today = datetime.now(UTC).date()
    year_ago = today - timedelta(days=365)

    from_bound, from_excl = audit_router._parse_date_bound(year_ago.isoformat(), end_of_day=False)
    to_bound, to_excl = audit_router._parse_date_bound(today.isoformat(), end_of_day=True)
    assert from_excl is False
    assert to_excl is True
    assert from_bound < to_bound

    sample_row = AuditLog(
        id=uuid4(),
        tenant_id=uuid4(),
        user_id=uuid4(),
        action="USER_ANONYMIZED",
        entity_type="user",
        entity_id=uuid4(),
        metadata_={"target_role": "waiter"},
        created_at=datetime.now(UTC),
    )
    csv_text = "".join(audit_router._iter_audit_csv([sample_row]))
    parsed = list(csv.reader(io.StringIO(csv_text)))
    assert len(parsed) == 2
    assert tuple(parsed[0]) == audit_router._CSV_HEADERS
    assert parsed[1][3] == "USER_ANONYMIZED"

    ts_text = MANAGER_DASHBOARD_TS_PATH.read_text(encoding="utf-8")
    match = re.search(r"export const AUDIT_CSV_HEADERS = \[(.*?)\] as const;", ts_text, re.DOTALL)
    assert match is not None
    ts_headers = tuple(re.findall(r'"([^"]+)"', match.group(1)))
    assert ts_headers == audit_router._CSV_HEADERS
